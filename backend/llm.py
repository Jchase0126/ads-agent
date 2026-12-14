"""Minimal OpenAI-compatible chat-completions client (stdlib only).

Works with GLM (open.bigmodel.cn), DeepSeek, OpenAI, Ollama, vLLM — anything
that speaks the /chat/completions protocol with function calling.

深度思考（reasoning）：请求侧按 [llm] thinking 配置决定是否携带 thinking 参数
（智谱 GLM 官方协议 {"type": "enabled"}；DeepSeek V3.x+/v4 系列无需参数、
默认就流式返回 reasoning_content）。思考内容以增量回调的形式交给调用方
实时转发到面板，单独拼装为 reasoning_content 供同轮工具调用回传。

传输层走 SSE 流式（stream=True），增量通过回调给出、最终拼装成与
非流式相同的 message 结构；chat() 只是 chat_stream 的便捷封装。
"""

from __future__ import annotations

import base64
import http.client
import json
import random
import re
import select
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import adslog


def normalize_base_url(base_url: str) -> str:
    """Complete known official service roots without changing custom API paths."""
    base_url = base_url.strip().rstrip("/")
    parsed = urllib.parse.urlsplit(base_url)
    if (parsed.scheme in ("http", "https")
            and parsed.netloc.lower() in ("api.stepfun.com", "api.stepfun.ai")
            and not parsed.path and not parsed.query and not parsed.fragment):
        return base_url + "/v1"
    return base_url


class LLMError(RuntimeError):
    pass


class StreamIncomplete(LLMError):
    """流式响应异常中断（连接提前结束 / 没有 [DONE] 结束标志）。"""

    def __init__(self, message: str, partial_message: dict | None = None):
        super().__init__(message)
        self.partial_message = partial_message or {}


# 深度思考参数只在确认支持的官方接口上默认开启；其它网关靠 [llm] thinking=on 显式打开
_THINKING_HOST_SUFFIXES = ("bigmodel.cn", "zhipuai.cn")
# 本机推理服务（Ollama / vLLM / LM Studio 等）通常不需要 API Key：
# 是否需要密钥是服务能力，不是统一强制要求。
_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1", "0.0.0.0")
# 临时故障（限流 / 服务端抖动）的有限重试
_TRANSIENT_RETRIES = 2
# 退避基数（秒）：attempt i → base * 2**i * uniform(0.5, 1.5)（2026-11-27，
# 发现6，原固定线性 1.5/3.0s）：固定退避会让被同一拍限流的多个会话按同一
# 节拍再次打向网关，指数拉开间隔、抖动打散时间点；重试次数上限不变。
_TRANSIENT_BACKOFF = 1.5

# 读 / 建连超时的兜底默认（与 config.DEFAULTS 的 llm_timeout_s /
# llm_connect_timeout_s 对齐；cfg 缺键时用，行为不变）
_DEFAULT_READ_TIMEOUT_S = 240.0
_DEFAULT_CONNECT_TIMEOUT_S = 15.0

# ---- 连接池（2026-11-27，发现1）--------------------------------------
# 原实现每次 urlopen 都新建 TCP+TLS（urllib 默认发 Connection: close），主
# 循环一步一请求、一轮 60+ 步，每步白付一次握手。按 (scheme, host, port)
# 维护少量空闲长连接，HTTP/HTTPS 都复用，请求头不再发 Connection: close。
# server.py 是 ThreadingHTTPServer，chat / chat_stream 会被多线程并发调用，
# 池的取 / 还 / 建都要考虑并发：取与还过 _POOL_LOCK，建连放锁外。
_POOL_LOCK = threading.Lock()
_POOL: dict = {}            # (scheme, host, port) -> [(conn, 进入空闲的时刻)]
_POOL_MAX_PER_HOST = 4      # 每个目标最多缓存的空闲连接数；池满直接关闭
_POOL_IDLE_S = 60.0         # 空闲超过该秒数视为陈旧，取出时丢弃重建

# ---- 网关兼容性探测的模块级缓存（2026-11-27，发现4）------------------
# 原缓存在 call_cfg["_stream_compatibility"]，主循环每轮清零，网关不认识
# 可选字段（如 stream_options）时每轮第一步都要白吃一次 400。按 profile
# 存进程级 dict 跨轮生效；call_cfg 里的 dict 若存在则同步写入保持兼容。
_COMPAT_CACHE: dict = {}
_COMPAT_LOCK = threading.Lock()

# tests 用假 urlopen 替换 urllib.request.urlopen 注入响应；进程启动时记下
# 原版引用，请求时发现被换掉就走旧 urlopen 通道（替身语义不变），否则走
# 池化连接。
_ORIG_URLOPEN = urllib.request.urlopen


def _backoff_s(attempt: int) -> float:
    """瞬时故障重试退避：指数 + 抖动（见 _TRANSIENT_BACKOFF 注释）。"""
    return _TRANSIENT_BACKOFF * (2 ** attempt) * random.uniform(0.5, 1.5)


def _positive_num(cfg: dict, key: str, default: float) -> float:
    """读 cfg 里的正数配置；缺键 / 非法 / 非正值都回落默认值。"""
    try:
        value = float(cfg.get(key, default))
    except (TypeError, ValueError):
        value = float(default)
    return value if value > 0 else float(default)


def _quiet_close(conn) -> None:
    try:
        conn.close()
    except Exception:  # noqa: BLE001 —— 关不掉的连接没有任何可补救动作
        pass


def _pool_key(u: str) -> tuple:
    p = urllib.parse.urlsplit(u)
    port = p.port
    if port is None:
        port = 443 if p.scheme == "https" else 80
    return (p.scheme, (p.hostname or "").lower(), port)


def _request_path(u: str) -> str:
    p = urllib.parse.urlsplit(u)
    return (p.path or "/") + (f"?{p.query}" if p.query else "")


def _resolve_proxy(u: str):
    """目标 URL 应走的代理 URL，无代理返回 None（2026-11-28：池化直连曾
    丢掉旧 urlopen 的环境变量代理支持，这里补齐且行为对齐——getproxies()
    读 http_proxy/https_proxy（小写大写都认，Windows 兼容注册表设置），
    no_proxy / 注册表例外列表由 proxy_bypass() 排除。"""
    p = urllib.parse.urlsplit(u)
    proxy = urllib.request.getproxies().get(p.scheme)
    if not proxy:
        return None
    if (p.hostname or "") and urllib.request.proxy_bypass(p.netloc):
        return None
    return proxy


def _proxy_auth_headers(proxy_url: str) -> dict:
    """代理 URL 带 user:pass@ 时生成 Proxy-Authorization（Basic）。"""
    p = urllib.parse.urlsplit(proxy_url)
    if not p.username:
        return {}
    userpass = f"{urllib.parse.unquote(p.username)}:{urllib.parse.unquote(p.password or '')}"
    token = base64.b64encode(userpass.encode("utf-8")).decode("ascii")
    return {"Proxy-Authorization": f"Basic {token}"}


def _conn_healthy(conn) -> bool:
    """空闲连接的简单健康检查：socket 还在，且没有挂起的可读数据 ——
    可读意味着对端已半关（EOF）或上次响应没排空（连接已污染），都该丢弃。"""
    sock = getattr(conn, "sock", None)
    if sock is None:
        return False
    try:
        pending, _, _ = select.select([sock], [], [], 0)
    except (OSError, ValueError):
        return False
    return not pending


def _pool_acquire(key: tuple, connect_timeout: float, read_timeout: float):
    """取一条连接：优先复用池里的健康连接，池空 / 全不健康则新建。
    返回 (conn, 是否复用)。新建在锁外做，不把并发请求串行化。
    key 尾位是代理标识（空串=直连）：HTTPS 经代理走 CONNECT 隧道
    （set_tunnel，TLS 仍与目标端到端），HTTP 由代理按绝对请求行转发。"""
    scheme, host, port, proxy = key
    now = time.monotonic()
    with _POOL_LOCK:
        bucket = _POOL.get(key)
        while bucket:
            conn, idle_since = bucket.pop()
            if now - idle_since > _POOL_IDLE_S or not _conn_healthy(conn):
                _quiet_close(conn)  # 陈旧 / 已被服务端关掉：丢弃看下一条
                continue
            sock = getattr(conn, "sock", None)
            if sock is not None:
                sock.settimeout(read_timeout)
            return conn, True
    if proxy:
        pp = urllib.parse.urlsplit(proxy)
        p_port = pp.port or (443 if (pp.scheme or "http") == "https" else 80)
        # 连接类按目标 scheme 选（2026-11-28）：https 目标必须用
        # HTTPSConnection——它会在 CONNECT 隧道建好后对目标做 TLS 握手
        # （与旧 urlopen 的 do_open 同法）；按代理 scheme 选会让隧道内
        # 变成明文，TLS 服务端等不到 ClientHello，双方互等直至超时。
        conn_cls = (http.client.HTTPSConnection if scheme == "https"
                    else http.client.HTTPConnection)
        conn = conn_cls(pp.hostname or "", p_port, timeout=connect_timeout)
        if scheme == "https":
            # 隧道建到目标 host:port；代理要认证时 CONNECT 带凭据头
            conn.set_tunnel(host, port,
                            headers=_proxy_auth_headers(proxy) or None)
    else:
        conn_cls = (http.client.HTTPSConnection if scheme == "https"
                    else http.client.HTTPConnection)
        conn = conn_cls(host, port, timeout=connect_timeout)
    conn.connect()  # 显式建连：connect 阶段吃 connect_timeout（含隧道握手）
    sock = getattr(conn, "sock", None)
    if sock is not None:
        sock.settimeout(read_timeout)  # 之后读阶段吃读超时
    return conn, False


def _pool_release(key: tuple, conn) -> None:
    with _POOL_LOCK:
        bucket = _POOL.setdefault(key, [])
        if len(bucket) >= _POOL_MAX_PER_HOST:
            _quiet_close(conn)  # 池满：不积压空闲连接
            return
        bucket.append((conn, time.monotonic()))


class _PooledResponse:
    """http.client.HTTPResponse 的池化包装。对外保持旧 urlopen 返回对象的
    「逐行迭代 + close()」协议（SSE 逐行语义不变）；close 时尽力排空残余
    字节再归还连接，排不空（流中断 / 读超时）就丢弃，绝不带病复用。"""

    __slots__ = ("_resp", "_conn", "_key", "_done")

    def __init__(self, resp, conn, key: tuple):
        self._resp = resp
        self._conn = conn
        self._key = key
        self._done = False

    def __iter__(self):
        return self

    def __next__(self):
        return self._resp.__next__()  # SSE 逐行读取，与旧实现一致

    def read(self, *args):
        return self._resp.read(*args)

    def close(self):
        if self._done:
            return
        self._done = True
        resp, conn, key = self._resp, self._conn, self._key
        self._resp = self._conn = None
        reusable = False
        try:
            if not resp.will_close:
                # 提前 break（收到 [DONE]）会留下尾部换行等残余字节，带着
                # 残留复用会污染下一次响应；短超时内排空成功才归还。
                sock = getattr(conn, "sock", None)
                if sock is not None:
                    sock.settimeout(2.0)
                resp.read()
                reusable = (resp.isclosed()
                            and getattr(conn, "sock", None) is not None)
        except Exception:  # noqa: BLE001 —— 排空失败一律视为不可复用
            reusable = False
        if reusable:
            _pool_release(key, conn)
        else:
            _quiet_close(conn)


class _PooledHTTPError(urllib.error.HTTPError):
    """>=400 的池化错误响应：read / close 显式转发到 _PooledResponse，不依赖
    addinfourl 对 fp 的包装行为；_transient / except HTTPError 按旧类型识别。"""

    def __init__(self, url, code, msg, hdrs, resp):
        super().__init__(url, code, msg, hdrs, None)
        self._resp = resp

    def read(self, *args):
        if self._resp is None:
            return b""
        return self._resp.read(*args)

    def close(self):
        resp, self._resp = self._resp, None
        if resp is not None:
            resp.close()


def local_service(base_url: str) -> bool:
    host = urllib.parse.urlsplit(base_url or "").hostname or ""
    return host in _LOCAL_HOSTS


def thinking_requested(cfg: dict) -> bool:
    """cfg["llm_thinking"]: auto（默认，仅智谱官方接口）/ on / off。"""
    mode = str(cfg.get("llm_thinking", "auto")).strip().lower()
    if mode in ("off", "0", "false", "no"):
        return False
    if mode in ("on", "1", "true", "yes"):
        return True
    host = urllib.parse.urlsplit(cfg.get("llm_base_url", "")).hostname or ""
    return any(host == s or host.endswith("." + s) for s in _THINKING_HOST_SUFFIXES)


def _build_body(cfg: dict, messages: list, tools: list | None, stream: bool) -> dict:
    body = {
        "model": cfg["llm_model"],
        "messages": messages,
        "temperature": 0.3,
        "stream": bool(stream),
    }
    if stream:
        # 流式响应默认不带 token 统计；OpenAI 兼容协议要靠 stream_options 打开，
        # 否则输入/输出/缓存命中用量永远拿不到（面板只能退化成估算）。
        body["stream_options"] = {"include_usage": True}
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    if thinking_requested(cfg):
        body["thinking"] = {"type": "enabled"}
        # GLM 官方约束：思考模式下 temperature 用服务端默认值最稳，干脆不带
        body.pop("temperature", None)
    return body


def _merge_usage(base: dict | None, extra: dict | None) -> dict | None:
    """把流式响应里分散在多块的 usage 合并成一个（provider 原始结构，不改名）。

    有的服务先发 ``total_tokens``、再单独发 ``prompt_tokens_details``；整体替换
    会丢掉前面的字段，所以逐键合并，嵌套 dict（prompt_tokens_details /
    completion_tokens_details 等）再递归合并一层。空值（None / "" / {} / []）
    不覆盖已有值，非空新值覆盖旧值。
    """
    if not isinstance(extra, dict) or not extra:
        return base
    merged = dict(base) if isinstance(base, dict) else {}
    for key, value in extra.items():
        if value is None or value == "" or value == {} or value == []:
            continue
        if isinstance(value, dict):
            nested = _merge_usage(merged.get(key) if isinstance(merged.get(key), dict) else None,
                                  value)
            if nested:
                merged[key] = nested
            continue
        merged[key] = value
    return merged


def _reasoning_policy(detail: str) -> str:
    """仅依据错误描述与字段路径判断，忽略网关回显的 input。"""
    try:
        data = json.loads(detail)
    except ValueError:
        if detail.lstrip().startswith(("{", "[")):
            return ""  # 不从截断的 JSON 中猜测
        data = detail
    if isinstance(data, dict):
        data = data.get("error", data.get("detail", data))
    result = ""
    for item in data if isinstance(data, list) else [data]:
        if isinstance(item, str):
            item = {"message": item}
        if not isinstance(item, dict):
            continue
        msg = str(item.get("message") or item.get("msg") or "").lower()
        loc = item.get("loc") or item.get("param") or ""
        field = str(loc[-1] if isinstance(loc, list) else loc).split(".")[-1]
        code = item.get("code") or item.get("type")
        if field != "reasoning_content" and "reasoning_content" not in msg:
            continue
        if re.search(r"\b(required|missing|must be provided)\b", msg):
            return "keep"
        if (field == "reasoning_content" and code in
                ("extra_forbidden", "value_error.extra", "unknown_parameter", "unsupported_parameter")
                or re.search(
                    r"""(?:unknown|unsupported|unrecognized|unexpected) (?:request )?"""
                    r"""(?:field|parameter|argument|key)[: '"`]*(?:messages[.\[\]0-9]+)?reasoning_content\b|"""
                    r"""\breasoning_content['"`]* (?:field )?(?:is )?(?:not allowed|not supported|unsupported|not permitted)""",
                    msg)):
            result = "drop"
        else:
            return "keep"
    return result


def chat_stream(cfg: dict, messages: list, tools: list | None = None, timeout: float | None = None,
                on_reasoning=None, on_content=None) -> tuple:
    """流式请求一次对话补全，返回拼装完成的 (assistant message, usage)。

    timeout：显式读超时（秒）；None（默认）时读配置 [llm] timeout_s
    （默认 240，行为不变），建连阶段另用 [llm] connect_timeout_s。

    on_reasoning / on_content 收到的都是**增量**文本（思考内容 / 正文），
    不关心传 None 即可。返回的 message 与 OpenAI 非流式结构一致：
      {"role": "assistant", "content": str, "tool_calls": [...]?, "complete": bool}
    如流中出现思考字段，message 另含 reasoning_content，不混入正文。``usage`` 是流里各块 usage 的**合并**结果
    （provider 原始结构不改名；DeepSeek / GLM 在收尾块里带，个别服务没有则为
    None，调用方估算兜底）。为拿到 token 统计，流式请求默认带
    ``stream_options.include_usage``；网关不认这个字段（HTTP 400）时自动去掉
    重试一次，不影响整轮对话。

    完整性（2026-10-02）：
      * 正常结束 = 收到 [DONE] 结束标志；message["complete"] 如实标注；
      * 连接提前结束（没收到 [DONE]）且带了 tool_calls 时抛
        StreamIncomplete —— 调用方**绝不能执行残缺响应里的工具调用**；
      * 连不上 / 限流 / 5xx 在**收到任何流数据之前**自动重试
        （有限次数、退避）；已经开始吐字后中断则抛 StreamIncomplete。

    API Key：本机服务（127.0.0.1 / localhost 等）不强制要求密钥；
    远程服务缺密钥才报错。
    """
    api_key = cfg.get("llm_api_key", "")
    base_url = normalize_base_url(cfg["llm_base_url"])
    if not api_key and not local_service(base_url):
        raise LLMError(
            "未配置 LLM API Key：请在 config.ini 的 [llm] api_key 填写，"
            "或设置环境变量 ADS_AGENT_API_KEY"
        )

    url = base_url + "/chat/completions"
    body = _build_body(cfg, messages, tools, stream=True)

    # 超时配置化（2026-11-27，发现3）：timeout 形参显式传入优先；None 时读
    # [llm] timeout_s（默认 240，行为不变）。http.client 分阶段用：建连
    # （TCP/TLS 握手）用 connect 超时快速失败，连上后读阶段用读超时。
    read_t = (float(timeout) if timeout is not None
              else _positive_num(cfg, "llm_timeout_s", _DEFAULT_READ_TIMEOUT_S))
    connect_t = _positive_num(cfg, "llm_connect_timeout_s",
                              _DEFAULT_CONNECT_TIMEOUT_S)
    # 代理支持（2026-11-28）：环境变量 http_proxy/https_proxy 生效，
    # no_proxy 例外由 proxy_bypass 排除（与旧 urlopen 行为对齐）；池键带上
    # 代理标识，直连与走代理的连接互不混用。HTTPS 走 CONNECT 隧道，
    # 普通 http 由代理按绝对请求行转发。
    scheme = _pool_key(url)[0]
    proxy = _resolve_proxy(url)
    pool_key = _pool_key(url) + (proxy or "",)
    proxied_http = bool(proxy) and scheme == "http"
    req_path = url if proxied_http else _request_path(url)  # 代理要绝对请求行

    def _headers() -> dict:
        h = {"Content-Type": "application/json"}
        if api_key:
            h["Authorization"] = f"Bearer {api_key}"
        return h

    def _open_pooled(payload: bytes):
        # 池化发送（2026-11-27，发现1）。复用的空闲连接可能已被服务端关掉
        # （keep-alive 到期）：请求发出 / 响应头取回阶段断开且一个字节都没
        # 收到时，丢弃旧连接原样重建重发一次 —— 这是现有瞬时重试语义的延伸；
        # 读流开始后的断连不经过这里，仍走 StreamIncomplete 原路径，绝不重放。
        headers = _headers()
        if proxied_http:
            # 经 HTTP 代理转发普通 http 请求：连接对象指向代理，需显式带
            # 目标 Host 头（http.client 见 headers 含 host 会跳过默认值），
            # 代理带凭据时补 Proxy-Authorization。
            headers["Host"] = urllib.parse.urlsplit(url).netloc
            headers.update(_proxy_auth_headers(proxy))
        for rebuild in (0, 1):
            conn, from_pool = _pool_acquire(pool_key, connect_t, read_t)
            try:
                conn.request("POST", req_path, body=payload, headers=headers)
                resp = conn.getresponse()
            except (ConnectionError, BrokenPipeError, ConnectionResetError,
                    TimeoutError, OSError, http.client.HTTPException):
                _quiet_close(conn)
                if from_pool and rebuild == 0:
                    continue  # 池里的陈旧连接：重建一条原样重发
                raise
            if resp.status >= 400:
                # 对齐 urlopen 行为：>=400 包成 HTTPError 抛出，错误体挂
                # 池化响应，close 时把连接归还池或丢弃
                raise _PooledHTTPError(url, resp.status, resp.reason or "",
                                       resp.headers,
                                       _PooledResponse(resp, conn, pool_key))
            return _PooledResponse(resp, conn, pool_key)
        raise LLMError(f"无法连接 LLM 接口 {url}: 连接重建重试耗尽")  # 理论不可达

    def _open(b: dict):
        payload = json.dumps(b, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8", errors="backslashreplace")
        if urllib.request.urlopen is not _ORIG_URLOPEN:
            # 测试替身接管了 urlopen（tests 用假 urlopen 注入响应）：走旧通道
            # 保证替身拿到的仍是 urllib Request；生产路径走上面的池化连接。
            req = urllib.request.Request(url, data=payload,
                                         headers=_headers(), method="POST")
            return urllib.request.urlopen(req, timeout=read_t)
        return _open_pooled(payload)

    def _error_detail(e: urllib.error.HTTPError) -> str:
        detail = ""
        try:
            detail = e.read(65536).decode("utf-8", errors="replace")
        except Exception:
            pass
        finally:
            try:
                e.close()  # 池化连接要在读完错误体后归还 / 丢弃
            except Exception:  # noqa: BLE001
                pass
        return detail

    def _http_error(e, detail):
        # 上游错误响应里可能回显请求头/密钥，进日志前脱敏
        return LLMError(f"LLM 接口返回 HTTP {e.code}: {adslog.redact(detail[:500])}")

    def _transient(e) -> bool:
        """限流 / 服务端临时故障 / 连接抖动 —— 流未开始时值得重试。"""
        if isinstance(e, urllib.error.HTTPError):
            return e.code in (408, 429, 500, 502, 503, 504)
        return isinstance(e, (urllib.error.URLError, TimeoutError,
                              ConnectionError, OSError))

    # 网关/模型不认识的**可选**请求字段：见到 400 就逐个去掉重试一次，
    # 绝不让整轮对话因为一个附加字段失败。顺序沿用历史行为（先 thinking），
    # 再降级新增的 stream_options。
    _droppable = ("thinking", "stream_options")
    compatibility = cfg.get("_stream_compatibility")
    profile = (base_url, body.get("model"), bool(tools),
               tuple(k for k in _droppable if k in body))
    # 读取优先模块级缓存（2026-11-27，发现4）：call_cfg 里的 dict 每轮被
    # 清空，模块级缓存跨轮有效；旧 dict 若已带值（外部预填）仍然认。
    with _COMPAT_LOCK:
        cached = _COMPAT_CACHE.get(profile)
    if cached is None and compatibility is not None:
        cached = compatibility.get(profile)

    def _drop_fields(fields):
        adapted = {k: v for k, v in body.items() if k not in fields}
        if "thinking" in fields:
            adapted["temperature"] = 0.3
        return adapted

    removed = list(cached or ())
    body_try = _drop_fields(removed) if removed else body

    def _open_adaptive():
        nonlocal body, body_try, cached
        while True:
            try:
                return _open(body_try)
            except urllib.error.HTTPError as e:
                if e.code not in (400, 422):
                    raise
                detail = _error_detail(e)
                policy = _reasoning_policy(detail)
                if policy == "drop" and any(
                        m.get("role") == "assistant" and "reasoning_content" in m
                        for m in body["messages"]):
                    # 只改本次请求副本，不污染历史或跨轮缓存。
                    body = dict(body, messages=[
                        {k: v for k, v in m.items() if k != "reasoning_content"}
                        if m.get("role") == "assistant" else m for m in body["messages"]])
                    body_try = _drop_fields(removed)
                    continue
                drop = next((k for k in _droppable if k in body_try), None)
                if policy or e.code != 400 or (cached is None and drop is None):
                    raise _http_error(e, detail) from e
                if cached is not None:
                    # A cached profile may stop working after a gateway change.
                    # 两级缓存一起失效（2026-11-27）：网关改回又认这些字段时，
                    # 下次请求要原样带上，探测能重新学到。
                    if compatibility is not None:
                        compatibility.pop(profile, None)
                    with _COMPAT_LOCK:
                        _COMPAT_CACHE.pop(profile, None)
                    cached = None
                    removed.clear()
                    body_try = body
                else:
                    removed.append(drop)
                    body_try = _drop_fields(removed)

    message: dict = {"role": "assistant", "content": "", "complete": False}
    calls: dict = {}
    usage = None
    resp = None
    last_err: Exception | None = None
    content_parts: list = []
    reasoning_parts: list = []
    seen_reasoning = False

    def _assemble():
        # 收尾一次性拼装（2026-11-27，发现7）：正文 parts join 代替逐块 +=，
        # tool_calls 排序列表也只建一次；slots 里的调用对象与 message 共享，
        # 中断异常的 partial_message 仍带上已收到的内容。
        message["content"] = "".join(content_parts)
        if seen_reasoning or reasoning_parts:
            message["reasoning_content"] = "".join(reasoning_parts)
        if calls:
            for slot in calls.values():
                args = slot["function"]["arguments"]
                if isinstance(args, list):
                    slot["function"]["arguments"] = "".join(args)
            message["tool_calls"] = [calls[k] for k in sorted(calls)]

    for attempt in range(_TRANSIENT_RETRIES + 1):
        message = {"role": "assistant", "content": "", "complete": False}
        calls, usage = {}, None
        content_parts = []
        reasoning_parts = []
        seen_reasoning = False
        try:
            resp = _open_adaptive()
        except urllib.error.HTTPError as e:
            if _transient(e) and attempt < _TRANSIENT_RETRIES:
                last_err = e
                # 丢弃未读完的错误响应体，别让池化连接带着残响应回池
                try:
                    e.close()
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(_backoff_s(attempt))
                continue
            raise _http_error(e, _error_detail(e)) from e
        except _transient_error_types() as e:
            if attempt < _TRANSIENT_RETRIES:
                last_err = e
                time.sleep(_backoff_s(attempt))
                continue
            raise LLMError(f"无法连接 LLM 接口 {url}: {e}") from e

        received_any = False
        done_seen = False
        try:
            for raw in resp:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue  # SSE 注释 / 空行 / 心跳
                received_any = True
                payload = line[5:].strip()
                if payload == "[DONE]":
                    done_seen = True
                    break
                try:
                    chunk = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                if isinstance(chunk.get("usage"), dict) and chunk["usage"]:
                    # 各块可能只带一部分字段（total_tokens / details 分块发），
                    # 合并而不是整体替换，避免前面的字段被丢掉。
                    usage = _merge_usage(usage, chunk["usage"])
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                if "reasoning_content" in delta or "reasoning" in delta:
                    seen_reasoning = True
                r = delta.get("reasoning_content")
                if not isinstance(r, str) or not r:
                    r = delta.get("reasoning")
                if isinstance(r, str) and r:
                    reasoning_parts.append(r)
                    if on_reasoning:
                        on_reasoning(r)
                c = delta.get("content")
                if isinstance(c, str) and c:
                    content_parts.append(c)
                    if on_content:
                        on_content(c)
                for i, tcd in enumerate(delta.get("tool_calls") or []):
                    idx = tcd.get("index", i)
                    slot = calls.setdefault(idx, {"id": "", "type": "function",
                                                  "function": {"name": "", "arguments": []}})
                    # 与 message 共享调用对象：后续增量原位补齐，也让中断异常
                    # 保留已收到的调用（收尾时 arguments 统一 join 成串）。
                    # 只有 complete=True 才能交给 Agent 执行。
                    if tcd.get("id"):
                        slot["id"] = tcd["id"]
                    fn = tcd.get("function") or {}
                    if fn.get("name"):
                        slot["function"]["name"] = fn["name"]
                    if fn.get("arguments"):
                        slot["function"]["arguments"].append(fn["arguments"])
        except _transient_error_types() as e:
            if not received_any and attempt < _TRANSIENT_RETRIES:
                # 一个字节都没收到（issue #4/#3：读超时，"已接收 0 字正文"）：
                # 回调没被碰过，界面上什么都没显示，重试零重复风险 —— 与
                # "连接就失败"同权，走瞬时故障重试。
                last_err = e
                time.sleep(_backoff_s(attempt))
                continue
            # 流中途断开：重试会重复已发给回调的内容（思考/正文会重复显示），
            # 所以只要已经收到过数据就不再自动重试，如实报告中断
            _assemble()  # 先拼装再抛，partial_message 的 content 才是全文
            raise StreamIncomplete(
                f"模型响应流在传输中中断（已接收 {len(message['content'])} 字正文），"
                f"请重试：{type(e).__name__}: {e}",
                partial_message=message,
            ) from e
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass

        _assemble()
        message["complete"] = done_seen
        if not done_seen:
            # 没有 [DONE]：流被服务端/网络提前掐断。带工具调用的残缺响应
            # 绝不能执行（参数很可能没拼完）；纯文本残缺响应打上标记交调用方。
            if calls:
                raise StreamIncomplete(
                    "模型响应流异常中断（未收到结束标志），其中的工具调用不完整，"
                    "已阻止执行。请重试。",
                    partial_message=message,
                )
            return message, usage
        if removed:
            # 兼容缓存双写（2026-11-27，发现4）：模块级缓存跨轮生效；
            # call_cfg 里的 dict 若存在也同步写入，保持旧调用方可见。
            with _COMPAT_LOCK:
                _COMPAT_CACHE[profile] = tuple(removed)
            if compatibility is not None:
                compatibility[profile] = tuple(removed)
        return message, usage

    # 重试耗尽（理论上不会到这里，attempt 循环里要么 return 要么 raise）
    raise LLMError(f"无法连接 LLM 接口 {url}: {last_err}")


def _transient_error_types() -> tuple:
    return (urllib.error.URLError, TimeoutError, ConnectionError, OSError)


def chat(cfg: dict, messages: list, tools: list | None = None,
         timeout: float | None = None) -> tuple:
    """Send one chat completion request, return (assistant message, usage).

    chat_stream 的便捷封装（内部也是流式，只是不关心增量）。message 结构：
      {"role": "assistant", "content": str|None, "tool_calls": [...]?}
    ``usage`` 是接口返回的 token 统计，个别服务不返回时为 None —— 调用方估算兜底。
    timeout 同 chat_stream：None 时读配置（[llm] timeout_s）。
    """
    return chat_stream(cfg, messages, tools=tools, timeout=timeout)


class ApiUnreachable(LLMError):
    """DNS/connection/timeout — the endpoint is not reachable at all."""


def list_models(base_url: str, api_key: str = "", timeout: int = 20) -> list[str]:
    """Fetch model ids from an OpenAI-compatible endpoint (GET /models).

    Raises ApiUnreachable when the host cannot be reached, LLMError otherwise
    (bad auth, missing /models endpoint, malformed payload).
    """
    url = normalize_base_url(base_url) + "/models"
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise LLMError(f"认证失败（HTTP {e.code}）：API 密钥无效或无权限") from e
        if e.code == 404:
            raise LLMError("模型列表路径返回 HTTP 404，请检查 API 地址是否包含版本路径（如 /v1）；若服务不支持模型列表，可手动添加模型") from e
        detail = ""
        try:
            detail = e.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            pass
        raise LLMError(f"服务返回 HTTP {e.code}: {detail}") from e
    except urllib.error.URLError as e:
        raise ApiUnreachable(f"无法连接 {url}: {e.reason}") from e
    except TimeoutError as e:
        raise ApiUnreachable(f"连接超时（>{timeout}s）：{url}") from e
    except json.JSONDecodeError as e:
        raise LLMError("响应不是有效的 JSON，可能不是 OpenAI 兼容接口") from e

    items = data.get("data") if isinstance(data, dict) else data
    ids: list[str] = []
    for item in items or []:
        mid = item.get("id") if isinstance(item, dict) else item
        if mid:
            ids.append(str(mid))
    if not ids:
        raise LLMError("接口可达，但未返回任何模型")
    return sorted(set(ids))
