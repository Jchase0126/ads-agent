# -*- coding: utf-8 -*-
"""线性电路快评求解器：批量修正节点分析（MNA）求 S 参数，纯 numpy，不依赖 ADS。

输入是 ``circuit_ir`` 的线性电路 IR；输出 S/Y 参数、稳定性判据，以及能直接喂给
``design_metrics.evaluate`` 的曲线 —— 评估口径与真实仿真完全一致，不另起一套。

方法
----
* 未知量：非地节点电压 + 每根传输线（TLIN）的支路电流。传输线以 ABCD 形式盖章，
  任何电长度下矩阵都有限（导纳形式在 θ=mπ 处发散）。
* 每个端口节点并上 1/z0 的终端电导后整体求逆得 ``Zt``，端口块给出
  ``S[k][m] = 2·Zt[k][m]/sqrt(z0_k·z0_m) − δ``。这种"带终端求逆"的写法在端口被
  理想短路或开路时仍然良态；Y 由 ``Zt⁻¹ − 1/z0`` 给出，客观上不存在的频点
  （端口被理想短路）置 NaN。
* 批量：同一电路的 N 组参数覆盖 × F 个频点展平成一个 ``(N·F, m, m)`` 的矩阵堆，
  分块后每块一次 ``np.linalg.solve``，不对候选做 Python 循环。
* Touchstone：数据对按列主序（S11 S21 S12 S22）；默认按幅度、相位分别线性插值
  （与 ADS 的 S1P/S2P 元件默认一致），``interp="ri"`` 为实虚部线性；越界取端值。

边界（首版）
----------
* 只做线性、集总元件 + 单根无耗传输线 + 数据文件 + 线性化三端器件的小信号稳态；
  噪声、非线性、直流工作点、电磁与寄生耦合都不在范围内 —— 这些必须回 ADS。
* 结果是"预筛与解释"用的收窄，不是签核：达标与否以 ADS 仿真为准。
* 1.x 格式的三端口及以上文件若带噪声数据块，首版不保证能正确识别数据块边界。
"""

from __future__ import annotations

import math
import os
from collections import OrderedDict

import circuit_ir

DEFAULT_Z0 = circuit_ir.DEFAULT_Z0
INTERP_MODES = circuit_ir.INTERP_MODES
GROUND = circuit_ir.GROUND

#: 单块批量矩阵允许的复数元素个数上限（约 64 MB），超过就分块求解
_CHUNK_BUDGET = 4_000_000
_TOUCHSTONE_CACHE_MAX = 32

_FREQ_UNITS = {"hz": 1.0, "khz": 1e3, "mhz": 1e6, "ghz": 1e9}
#: Touchstone 文件缓存：(规范路径, mtime_ns, 大小) → 解析结果
_TOUCHSTONE_CACHE = OrderedDict()


class LinsolveError(ValueError):
    """求解失败。``reason`` 机器可读，``context`` 带定位信息。"""

    def __init__(self, message: str, reason: str = "solve", **context):
        super().__init__(message)
        self.reason = reason
        self.context = context


def _np():
    try:
        import numpy
    except Exception as exc:  # noqa: BLE001
        raise LinsolveError("数值库 numpy 不可用：快评求解需要 numpy"
                            f"（{type(exc).__name__}: {exc}）", "no_numpy") from exc
    return numpy


# ---------------------------------------------------------------------------
# Touchstone 解析
# ---------------------------------------------------------------------------

def _number(token: str):
    try:
        return float(token.replace("D", "E").replace("d", "e"))
    except ValueError:
        return None


def _int(text: str):
    try:
        return int(str(text).strip())
    except ValueError:
        return None


def _load_touchstone(path: str) -> dict:
    """按路径读 Touchstone（带 mtime 缓存）；文件不存在报 ``file_not_found``。"""
    try:
        abspath = os.path.abspath(path)
        stat = os.stat(abspath)
    except OSError as exc:
        raise LinsolveError(f"Touchstone 文件不可读：{path}（{exc.strerror or exc}）",
                            "file_not_found", file=path) from exc
    key = (os.path.normcase(abspath), stat.st_mtime_ns, stat.st_size)
    cached = _TOUCHSTONE_CACHE.get(key)
    if cached is not None:
        _TOUCHSTONE_CACHE.move_to_end(key)
        return cached
    data = parse_touchstone(abspath)
    data["file"] = abspath
    _TOUCHSTONE_CACHE[key] = data
    while len(_TOUCHSTONE_CACHE) > _TOUCHSTONE_CACHE_MAX:
        _TOUCHSTONE_CACHE.popitem(last=False)
    return data


def clear_cache() -> None:
    """清空 Touchstone 缓存（测试或换了一批数据文件时用）。"""
    _TOUCHSTONE_CACHE.clear()


def _parse_reference(rest: str, nports):
    """Touchstone 2.0 的 [Reference] 行：逐端口实数参考阻抗。"""
    values = [v for v in (_number(t) for t in rest.split()) if v is not None]
    if nports and len(values) == nports:
        return values
    if nports and len(values) == 2 * nports and all(v == 0 for v in values[1::2]):
        return values[0::2]
    if nports and len(values) == 2 * nports:
        raise LinsolveError("Touchstone 2.0 的 [Reference] 给出了复数参考阻抗，快评只支持实数",
                            "bad_touchstone")
    raise LinsolveError(f"Touchstone 2.0 的 [Reference] 行无法解析：{rest!r}", "bad_touchstone")


def parse_touchstone(source, z0=None) -> dict:
    """解析 Touchstone 文件（1.x 与 2.0 的网络数据）。

    ``source`` 是文件路径或文件文本；``z0`` 给出时覆盖文件声明的参考阻抗。
    返回 ``{"freq": (N,) Hz, "S": (N,P,P), "z0": [逐端口], "nports", "fmt", "unit",
    "version", "source"}``。数据对按列主序排列（二端口即 S11 S21 S12 S22）。
    """
    np = _np()
    if isinstance(source, (str, os.PathLike)) and "\n" not in str(source) and os.path.isfile(source):
        origin = os.fspath(source)
        with open(origin, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    elif isinstance(source, (bytes, bytearray)):
        text, origin = bytes(source).decode("utf-8", "replace"), "<bytes>"
    elif isinstance(source, str):
        text, origin = source, "<text>"
    else:
        raise LinsolveError("Touchstone 源必须是文件路径或文本", "bad_touchstone")

    unit, fmt, kind = "ghz", "RI", "S"
    file_z0 = None
    z_list = None
    nports, version, section = None, 1, "network data"
    expected_rows = None
    pending, rows = [], []

    for raw in text.splitlines():
        line = raw.split("!", 1)[0].strip()
        if not line:
            continue
        if line.startswith("["):                              # Touchstone 2.0 关键字
            key, _, rest = line[1:].partition("]")
            key, rest = key.strip().lower(), rest.strip()
            if key == "version" or key.startswith("version "):
                # [Version 2.0] 的版本号写在括号内；2.0 文件没有 # 选项行，频率一律是 Hz
                number = rest or key.split(None, 1)[1]
                version = 2 if number.strip().startswith("2") else 1
                if version == 2:
                    unit = "hz"
            elif key == "number of ports":
                nports = _int(rest)
                if not nports or nports < 1:
                    raise LinsolveError(f"[Number of Ports] 无法解析：{rest!r}", "bad_touchstone")
            elif key == "number of frequencies":
                expected_rows = _int(rest)
            elif key == "reference":
                z_list = _parse_reference(rest, nports)
            elif key in ("network data", "noise data", "mixed mode order", "matrix format",
                         "frequency variant", "port variant", "bad data"):
                section = key
            continue
        if line.startswith("#"):
            tokens = iter(line[1:].replace("=", " ").split())
            for token in tokens:
                low = token.lower()
                if low in _FREQ_UNITS:
                    unit = low
                elif low in ("s", "y", "z"):
                    kind = low.upper()
                elif low in ("ri", "ma", "db"):
                    fmt = low.upper()
                elif low == "r":
                    file_z0 = _number(next(tokens, ""))
            continue
        if version == 2 and section != "network data":
            continue                                          # 噪声等其它分节跳过
        values = [_number(t) for t in line.split()]
        if pending:
            values = pending + values
        if nports is None:
            guess = math.sqrt((len(values) - 1) / 2.0)
            if len(values) < 3 or abs(guess - round(guess)) > 1e-9 or round(guess) < 1:
                raise LinsolveError("Touchstone 首行数据的列数不符合 1 + 2·P²（P 为端口数）",
                                    "bad_touchstone")
            nports = int(round(guess))
        need = 1 + 2 * nports * nports
        if nports <= 2 and version == 1:
            if len(values) != need:
                if rows:
                    break                                     # 网络数据结束，后面是噪声块
                raise LinsolveError(
                    f"Touchstone 数据行应有 {need} 个数，实际 {len(values)}：{line[:60]!r}",
                    "bad_touchstone")
            if any(v is None for v in values):
                raise LinsolveError(f"Touchstone 数据行含非数值：{line[:60]!r}", "bad_touchstone")
            rows.append(values)
        else:                                                 # ≥3 端口：一个频点跨多行
            if any(v is None for v in values):
                if rows:
                    break
                raise LinsolveError(f"Touchstone 数据行含非数值：{line[:60]!r}", "bad_touchstone")
            while len(values) >= need:
                rows.append(values[:need])
                values = values[need:]
            pending = values
        if expected_rows is not None and len(rows) >= expected_rows:
            break

    if not rows:
        raise LinsolveError("Touchstone 里没有网络数据", "bad_touchstone")
    if kind != "S":
        raise LinsolveError(f"Touchstone 只支持 S 参数（文件声明的是 {kind}）", "bad_touchstone")
    scale = _FREQ_UNITS[unit]
    order = sorted(range(len(rows)), key=lambda i: rows[i][0])
    freqs, kept = [], []
    for i in order:
        f_hz = rows[i][0] * scale
        if kept and f_hz == kept[-1]:
            continue                                          # 重复频率只留第一条
        if not (f_hz > 0 and math.isfinite(f_hz)):
            raise LinsolveError("Touchstone 的频率必须是正的有限数", "bad_touchstone")
        kept.append(f_hz)
        freqs.append(rows[i])
    if z0 is not None:
        z0s = [float(z0)] * nports
    elif z_list is not None:
        z0s = [float(v) for v in z_list]
    else:
        z0s = [float(file_z0 if file_z0 else DEFAULT_Z0)] * nports
    if any(not (z > 0 and math.isfinite(z)) for z in z0s):
        raise LinsolveError("Touchstone 参考阻抗必须是正的有限数", "bad_touchstone")

    S = np.zeros((len(freqs), nports, nports), dtype=complex)
    for i, row in enumerate(freqs):
        flat = row[1:]
        for k in range(nports * nports):
            a, b = flat[2 * k], flat[2 * k + 1]
            r, c = k % nports, k // nports                    # 列主序
            if fmt == "RI":
                value = complex(a, b)
            elif fmt == "MA":
                value = a * np.exp(1j * math.radians(b))
            else:                                             # DB
                value = (10.0 ** (a / 20.0)) * np.exp(1j * math.radians(b))
            S[i, r, c] = value
    return {"freq": np.array(kept, dtype=float), "S": S, "z0": z0s, "nports": nports,
            "fmt": fmt, "unit": unit, "version": version, "source": origin,
            "interp": "magphase"}


def interp_touchstone(ts: dict, freqs_hz, mode: str | None = None):
    """把 Touchstone 数据插值到目标频点，返回 ``(S (F,P,P), info)``。

    ``mode`` 为空时取 ``ts["interp"]``；越界取端值，``info`` 里给出外推的点数。
    """
    np = _np()
    mode = mode or ts.get("interp") or "magphase"
    if mode not in INTERP_MODES:
        raise LinsolveError(f"Touchstone 插值域只能是 {'/'.join(INTERP_MODES)}，实际 {mode!r}",
                            "bad_param")
    f = np.asarray(ts["freq"], dtype=float)
    S = np.asarray(ts["S"])
    target = np.atleast_1d(np.asarray(freqs_hz, dtype=float))
    out = np.empty((len(target),) + S.shape[1:], dtype=complex)
    if mode == "magphase":
        mag = np.abs(S)
        ang = np.unwrap(np.angle(S), axis=0)
        for idx in np.ndindex(S.shape[1:]):
            here = (slice(None),) + idx
            m = np.interp(target, f, mag[here])
            a = np.interp(target, f, ang[here])
            out[here] = m * np.exp(1j * a)
    else:
        for idx in np.ndindex(S.shape[1:]):
            here = (slice(None),) + idx
            out[here] = (np.interp(target, f, S[here].real)
                         + 1j * np.interp(target, f, S[here].imag))
    below = int(np.count_nonzero(target < f[0]))
    above = int(np.count_nonzero(target > f[-1]))
    info = {"mode": mode, "below": below, "above": above, "extrapolated": below + above,
            "f_min": float(f[0]), "f_max": float(f[-1])}
    return out, info


def _s2p_admittance(S, z0):
    """S2P 数据 → 二端口导纳 ``(F,2,2)``；``(I+S')`` 奇异的频点置 NaN。"""
    np = _np()
    z = np.asarray(z0, dtype=float)
    normalized = S * np.sqrt(z[:, None] / z[None, :])[None]    # Z0^(1/2) S Z0^(-1/2)
    plus = np.eye(2)[None] + normalized
    minus = np.eye(2)[None] - normalized
    det = plus[:, 0, 0] * plus[:, 1, 1] - plus[:, 0, 1] * plus[:, 1, 0]
    bad = ~np.isfinite(det) | (det == 0)
    Y = np.full(S.shape, np.nan, dtype=complex)
    good = ~bad
    if good.any():
        Y[good] = np.linalg.solve(plus[good], minus[good])
        Y[:, 0, :] *= 1.0 / z[0]
        Y[:, 1, :] *= 1.0 / z[1]
    return Y


# ---------------------------------------------------------------------------
# 电路准备：规范化、节点编号、元件分组
# ---------------------------------------------------------------------------

class _Plan:
    """规范化后的电路 + 节点编号 + 元件分组（与频率、候选参数无关的部分）。"""

    __slots__ = ("ir", "n_nodes", "n_branches", "m", "port_rows", "port_z", "admittance",
                 "y2port", "tlin", "xfer", "vccs", "counts", "params_of", "kind_of")

    def __init__(self, ir):
        try:
            self.ir = circuit_ir.normalize_ir(ir)
        except circuit_ir.CircuitIRError as exc:
            raise LinsolveError(str(exc), reason=exc.reason or "bad_ir") from exc
        index = {}

        def node(name):
            if name == GROUND:
                return 0
            if name not in index:
                index[name] = len(index) + 1
            return index[name]

        self.port_rows = [node(p["node"]) for p in self.ir["ports"]]
        self.port_z = [float(p["z0"]) for p in self.ir["ports"]]
        self.admittance, self.y2port, self.tlin, self.xfer, self.vccs = [], [], [], [], []
        self.params_of, self.kind_of, self.counts = {}, {}, {}
        for el in self.ir["elements"]:
            kind, eid, params = el["kind"], el["id"], el["params"]
            nodes = [node(n) for n in el["nodes"]]
            self.params_of[eid], self.kind_of[eid] = params, kind
            self.counts[kind] = self.counts.get(kind, 0) + 1
            if kind == "TLIN":
                if params["A"] != 0:
                    raise LinsolveError(
                        f"传输线 {eid} 的衰减 A={params['A']!r} 不为 0：首版只支持无耗传输线",
                        "unsupported_param", element=eid, param="A")
                self.tlin.append({"id": eid, "a": nodes[0], "b": nodes[1]})
            elif kind == "S2P":
                self.y2port.append({"id": eid, "a": nodes[0], "b": nodes[1]})
            elif kind in ("FET3", "BJT3"):
                self.xfer.append({"id": eid, "kind": kind, "nodes": nodes})
            elif kind == "VCCS":
                self.vccs.append({"id": eid, "out": nodes[:2], "ctl": nodes[2:]})
            else:                                   # R / L / C / S1P：两端导纳
                if kind == "S1P" and len(nodes) == 1:
                    nodes = [nodes[0], 0]
                self.admittance.append({"id": eid, "kind": kind, "a": nodes[0], "b": nodes[1]})
        self.n_nodes = len(index)
        self.n_branches = len(self.tlin)
        self.m = self.n_nodes + self.n_branches


def _check_freqs(freqs_hz):
    np = _np()
    freqs = np.atleast_1d(np.asarray(freqs_hz, dtype=float))
    if freqs.ndim != 1 or not freqs.size:
        raise LinsolveError("频点必须是非空的一维数组", "bad_freq")
    if not np.all(np.isfinite(freqs)) or not np.all(freqs > 0):
        raise LinsolveError("频点必须是正的有限数（Hz）", "bad_freq")
    return freqs


def _check_override(rule: str, value, eid: str, key: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise LinsolveError(f"批量覆盖 {eid}.{key} 必须是数值，实际 {value!r}", "bad_param",
                            element=eid, param=key)
    number = float(value)
    if not math.isfinite(number):
        raise LinsolveError(f"批量覆盖 {eid}.{key} 必须是有限数，实际 {value!r}", "bad_param",
                            element=eid, param=key)
    if rule == "pos" and not number > 0:
        raise LinsolveError(f"批量覆盖 {eid}.{key} 必须 > 0，实际 {number:g}", "bad_param",
                            element=eid, param=key)
    if rule == "nonneg" and number < 0:
        raise LinsolveError(f"批量覆盖 {eid}.{key} 必须 ≥ 0，实际 {number:g}", "bad_param",
                            element=eid, param=key)
    return number


def _batch_params(plan: _Plan, overrides_list):
    """``[{元件 id: {参数: 值}}]`` → ``{(id, 参数): 标量 或 (N,1) 数组}``（标量 = 全体候选相同）。"""
    np = _np()
    n = len(overrides_list)
    columns = {}
    for cand, overrides in enumerate(overrides_list):
        if overrides is None:
            continue
        if not isinstance(overrides, dict):
            raise LinsolveError("每个候选的覆盖必须是 {元件 id: {参数名: 值}} 形式的对象",
                                "bad_param", candidate=cand)
        for eid, changes in overrides.items():
            params = plan.params_of.get(eid) if isinstance(eid, str) else None
            if params is None:
                raise LinsolveError(f"覆盖引用了不存在的元件 id {eid!r}；电路里的元件："
                                    + ", ".join(sorted(plan.params_of)), "bad_param",
                                    candidate=cand, element=eid)
            if not isinstance(changes, dict):
                raise LinsolveError(f"覆盖 {eid!r} 必须是 {{参数名: 值}} 形式的对象，实际 {changes!r}",
                                    "bad_param", candidate=cand, element=eid)
            rules = {p.name: p.rule for p in circuit_ir.KINDS[plan.kind_of[eid]]["params"]}
            for key, value in changes.items():
                rule = rules.get(key)
                if rule is None:
                    raise LinsolveError(f"元件 {eid}（{plan.kind_of[eid]}）没有参数 {key!r}；可用："
                                        + ", ".join(rules), "bad_param", candidate=cand,
                                    element=eid, param=key)
                if rule not in ("pos", "nonneg", "finite"):
                    raise LinsolveError(f"批量覆盖只支持数值参数，{eid}.{key} 不是", "bad_param",
                                        candidate=cand, element=eid, param=key)
                column = columns.get((eid, key))
                if column is None:
                    column = np.full((n, 1), float(params[key]))
                    columns[(eid, key)] = column
                column[cand, 0] = _check_override(rule, value, eid, key)
    return columns


def _solve_many(a, b):
    """批量 ``solve``；奇异矩阵对应的位置置 NaN，返回 ``(x, 奇异下标数组)``。"""
    np = _np()
    try:
        return np.linalg.solve(a, b), None
    except np.linalg.LinAlgError:
        with np.errstate(all="ignore"):
            det = np.linalg.det(a)
        bad = ~np.isfinite(det) | (det == 0)
        out = np.full(b.shape, np.nan, dtype=complex)
        good = np.flatnonzero(~bad)
        for start in range(0, good.size, 4096):                # 再失败就逐个定位
            part = good[start:start + 4096]
            try:
                out[part] = np.linalg.solve(a[part], b[part])
            except np.linalg.LinAlgError:
                for j in part:
                    try:
                        out[j] = np.linalg.solve(a[j], b[j])
                    except np.linalg.LinAlgError:
                        out[j] = np.nan
                        bad[j] = True
        return out, np.flatnonzero(bad)


def _run(plan: _Plan, freqs, columns, n_cand):
    """核心求解：返回 ``(S (N,F,P,P), Zp (N,F,P,P), meta)``。"""
    np = _np()
    n_freq, m = len(freqs), plan.m
    n_port = len(plan.port_rows)
    omega = 2.0 * np.pi * freqs
    jw = 1j * omega
    eye = np.eye(n_port)
    scale = 1.0 / np.sqrt(np.outer(plan.port_z, plan.port_z))
    rhs = np.zeros((m, n_port))
    for k, row in enumerate(plan.port_rows):
        rhs[row - 1, k] = 1.0

    # 与候选无关、只与频率有关的部分先算好
    prepared = {}
    meta_touchstones, warnings = {}, []
    for item in plan.admittance:
        if item["kind"] != "S1P":
            continue
        params = plan.params_of[item["id"]]
        ts = _load_touchstone(params["file"])
        z0 = params["z0"] if params["z0"] is not None else ts["z0"][0]
        s11, info = interp_touchstone(ts, freqs, params["interp"])
        with np.errstate(all="ignore"):
            prepared[item["id"]] = (1.0 - s11[:, 0, 0]) / (z0 * (1.0 + s11[:, 0, 0]))
        meta_touchstones[item["id"]] = _touchstone_meta(ts, info, z0)
        if info["extrapolated"]:
            warnings.append(f"{item['id']} 有 {info['extrapolated']} 个频点落在数据范围外，已按端值外推")
    for item in plan.y2port:
        params = plan.params_of[item["id"]]
        ts = _load_touchstone(params["file"])
        s, info = interp_touchstone(ts, freqs, params["interp"])
        z0s = [params["z0"]] * 2 if params["z0"] is not None else ts["z0"]
        prepared[item["id"]] = _s2p_admittance(s, z0s)
        meta_touchstones[item["id"]] = _touchstone_meta(ts, info, z0s)
        if info["extrapolated"]:
            warnings.append(f"{item['id']} 有 {info['extrapolated']} 个频点落在数据范围外，已按端值外推")
        if np.isnan(prepared[item["id"]]).any():
            warnings.append(f"{item['id']} 在某些频点导纳不存在（数据文件在该频点呈理想短路）")

    S_all = np.empty((n_cand, n_freq, n_port, n_port), dtype=complex)
    Z_all = np.empty_like(S_all)
    singular = []
    chunk = max(1, min(n_cand, _CHUNK_BUDGET // max(1, n_freq * m * m)))
    port_slice = [row - 1 for row in plan.port_rows]

    def col(eid, key, start, stop):
        value = columns.get((eid, key))
        if value is None:
            return plan.params_of[eid][key]
        return value[start:stop]

    for start in range(0, n_cand, chunk):
        stop = min(n_cand, start + chunk)
        size = stop - start
        M = np.zeros((size, n_freq, m, m), dtype=complex)
        for k, row in enumerate(plan.port_rows):               # 端口终端电导 1/z0
            M[:, :, row - 1, row - 1] += 1.0 / plan.port_z[k]

        def add(a, b, y):
            if a:
                M[:, :, a - 1, a - 1] += y
            if b:
                M[:, :, b - 1, b - 1] += y
            if a and b:
                M[:, :, a - 1, b - 1] -= y
                M[:, :, b - 1, a - 1] -= y

        for item in plan.admittance:                           # R / L / C / S1P
            kind, eid = item["kind"], item["id"]
            if kind == "R":
                y = 1.0 / col(eid, "R", start, stop)
            elif kind == "L":
                y = 1.0 / (col(eid, "R", start, stop) + jw * col(eid, "L", start, stop))
            elif kind == "C":
                wc = jw * col(eid, "C", start, stop)
                y = wc / (1.0 + col(eid, "R", start, stop) * wc)
            else:
                y = prepared[eid]
            add(item["a"], item["b"], y)

        for item in plan.y2port:                               # S2P：2×2 导纳矩阵
            Y = prepared[item["id"]]
            for r, nr in enumerate((item["a"], item["b"])):
                if not nr:
                    continue
                for c, nc in enumerate((item["a"], item["b"])):
                    if nc:
                        M[:, :, nr - 1, nc - 1] += Y[:, r, c]

        for k, item in enumerate(plan.tlin):                   # 传输线：ABCD + 支路电流未知量
            eid, a, b = item["id"], item["a"], item["b"]
            i = plan.n_nodes + k + 1                      # 支路电流未知量（1 起，接在节点之后）
            theta = (math.pi / 180.0) * col(eid, "E", start, stop) * (freqs / col(eid, "F", start, stop))
            z_line = col(eid, "Z0", start, stop)
            cos_t = np.cos(theta)
            sin_t = np.sin(theta)
            if a:
                if b:
                    M[:, :, a - 1, b - 1] += 1j * sin_t / z_line
                M[:, :, a - 1, i - 1] -= cos_t
            if b:
                M[:, :, b - 1, i - 1] += 1.0
            if a:
                M[:, :, i - 1, a - 1] += 1.0
            if b:
                M[:, :, i - 1, b - 1] -= cos_t
            M[:, :, i - 1, i - 1] += 1j * z_line * sin_t

        for item in plan.xfer:                                 # FET3 / BJT3：3×3 不定导纳
            eid, kind, nodes = item["id"], item["kind"], item["nodes"]
            Y3 = _y3(kind, eid, nodes, jw, col, start, stop)
            for r, nr in enumerate(nodes):
                if not nr:
                    continue
                for c, nc in enumerate(nodes):
                    if nc:
                        M[:, :, nr - 1, nc - 1] += Y3[:, :, r, c]

        for item in plan.vccs:                                 # VCCS
            eid = item["id"]
            g = col(eid, "gm", start, stop) * np.exp(-jw * col(eid, "tau", start, stop))
            n_plus, n_minus = item["out"]
            cp, cm = item["ctl"]
            for node, sign in ((n_plus, 1.0), (n_minus, -1.0)):
                if not node:
                    continue
                if cp:
                    M[:, :, node - 1, cp - 1] += sign * g
                if cm:
                    M[:, :, node - 1, cm - 1] -= sign * g

        X, bad = _solve_many(M.reshape(size * n_freq, m, m),
                             np.broadcast_to(rhs, (size * n_freq, m, n_port)))
        if bad is not None:
            singular.extend((start + int(j) // n_freq, int(j) % n_freq) for j in bad)
        Zp = X.reshape(size, n_freq, m, n_port)[:, :, port_slice, :]
        Z_all[start:stop] = Zp
        S_all[start:stop] = 2.0 * Zp * scale - eye

    meta = {"n_nodes": plan.n_nodes, "n_branches": plan.n_branches, "n_ports": n_port,
            "kinds": dict(plan.counts), "touchstones": meta_touchstones,
            "singular": singular, "warnings": warnings}
    return S_all, Z_all, meta


def _y3(kind, eid, nodes, jw, col, start, stop):
    """FET3 / BJT3 的 3×3 不定导纳 ``(C,F,3,3)``，行列顺序与 IR 节点顺序一致。"""
    np = _np()
    if kind == "FET3":
        # 与 device_models.intrinsic_y3 相同的模型，下标顺序换成 (g, d, s)
        ygs = jw * col(eid, "cgs", start, stop)
        ygd = jw * col(eid, "cgd", start, stop)
        yds = jw * col(eid, "cds", start, stop)
        gds = col(eid, "gds", start, stop)
        gm = col(eid, "gm", start, stop) * np.exp(-jw * col(eid, "tau", start, stop))
        rows = ((ygs + ygd, -ygd, -ygs),
                (gm - ygd, ygd + yds + gds, -gm - yds - gds),
                (-gm - ygs, -yds - gds, ygs + yds + gds + gm))
    else:
        # 混合 π：rpi/cpi 接 b-e，cmu 接 b-c，gce 接 c-e，受控源 c→e 受控于 v_be
        ybe = 1.0 / col(eid, "rpi", start, stop) + jw * col(eid, "cpi", start, stop)
        ybc = jw * col(eid, "cmu", start, stop)
        yce = col(eid, "gce", start, stop)
        gm = col(eid, "gm", start, stop) * np.exp(-jw * col(eid, "tau", start, stop))
        rows = ((ybe + ybc, -ybc, -ybe),
                (gm - ybc, ybc + yce, -gm - yce),
                (-gm - ybe, -yce, gm + ybe + yce))
    out = np.zeros((stop - start, len(jw), 3, 3), dtype=complex)
    for r, row in enumerate(rows):
        for c, value in enumerate(row):
            value = np.broadcast_to(value, (stop - start, len(jw)))
            out[:, :, r, c] = value
    return out


def _touchstone_meta(ts, info, z0):
    z_list = z0 if isinstance(z0, list) else [z0]
    return {"file": ts.get("source", ""), "n_points": int(len(ts["freq"])),
            "f_min": info["f_min"], "f_max": info["f_max"], "fmt": ts["fmt"],
            "z0": list(z_list), "interp": info["mode"],
            "extrapolated": info["extrapolated"]}


# ---------------------------------------------------------------------------
# 公开 API
# ---------------------------------------------------------------------------

def solve(ir, freqs_hz, overrides=None, on_singular="raise"):
    """求单个电路的 S/Y 参数。

    ``overrides`` 形如 ``{"L1": {"L": 2e-9}}``（按元件 id 覆盖参数）。
    返回 ``{"S": (F,P,P), "Y": (F,P,P), "freq": (F,), "port_z": [...], "meta": {...}}``。
    ``on_singular="raise"``（默认）时矩阵在某个频点奇异就抛 ``LinsolveError``；
    ``"nan"`` 时该频点结果置 NaN、``meta["singular"]`` 列出频点下标。
    """
    freqs = _check_freqs(freqs_hz)
    plan = _Plan(ir)
    if overrides is not None:
        try:
            plan = _Plan(circuit_ir.apply_overrides(plan.ir, overrides))
        except circuit_ir.CircuitIRError as exc:
            raise LinsolveError(f"参数覆盖不合法：{exc}", reason=exc.reason or "bad_param") from exc
    S, Z, meta = _run(plan, freqs, {}, 1)
    if meta["singular"] and on_singular == "raise":
        where = ", ".join(f"{freqs[j]:.6g} Hz" for _c, j in meta["singular"][:8])
        raise LinsolveError(f"节点方程在 {len(meta['singular'])} 个频点奇异（{where}）："
                            f"电路在该频点没有唯一的端口响应", "singular",
                            freqs=[float(freqs[j]) for _c, j in meta["singular"]])
    return {"S": S[0], "Y": _port_admittance(Z[0], plan.port_z), "freq": freqs,
            "port_z": list(plan.port_z), "meta": meta}


def solve_batch(ir, freqs_hz, overrides_list):
    """同一电路的多组参数覆盖一起求解，返回 ``S (N,F,P,P)``。

    ``overrides_list`` 是 ``[{元件 id: {参数: 值}}, ...]``，空字典表示用电路原值。
    单个候选矩阵奇异时其结果为 NaN（不拖垮整批），细节见 ``solve_batch_ex``。
    """
    return solve_batch_ex(ir, freqs_hz, overrides_list)[0]


def solve_batch_ex(ir, freqs_hz, overrides_list):
    """``solve_batch`` 的完整版：返回 ``(S (N,F,P,P), meta)``。"""
    if not isinstance(overrides_list, (list, tuple)) or not overrides_list:
        raise LinsolveError("overrides_list 必须是非空列表，每项是一个候选的参数覆盖",
                            "bad_param")
    freqs = _check_freqs(freqs_hz)
    plan = _Plan(ir)
    columns = _batch_params(plan, overrides_list)
    S, _Z, meta = _run(plan, freqs, columns, len(overrides_list))
    return S, meta


def _port_admittance(Zp, port_z):
    """由带终端的端口阻抗块得端口导纳 ``Y = Z⁻¹ − 1/z0``；不存在的频点置 NaN。"""
    np = _np()
    n_port = len(port_z)
    eye = np.broadcast_to(np.eye(n_port), Zp.shape)
    Y, bad = _solve_many(Zp, eye)
    for k, z0 in enumerate(port_z):
        Y[:, k, k] -= 1.0 / z0
    if bad is not None:
        Y[bad] = np.nan
    return Y


def stability(S):
    """二端口稳定判据（向量化）：``{"K", "delta_abs", "mu"}``，形状为 S 去掉末两维。"""
    np = _np()
    S = np.asarray(S, dtype=complex)
    if S.ndim < 2 or S.shape[-2:] != (2, 2):
        raise LinsolveError("稳定性判据只对二端口定义", "bad_param")
    s11, s12, s21, s22 = S[..., 0, 0], S[..., 0, 1], S[..., 1, 0], S[..., 1, 1]
    delta = s11 * s22 - s12 * s21
    with np.errstate(divide="ignore", invalid="ignore"):
        K = (1.0 - np.abs(s11) ** 2 - np.abs(s22) ** 2 + np.abs(delta) ** 2) \
            / (2.0 * np.abs(s12 * s21))
        mu = (1.0 - np.abs(s11) ** 2) / (np.abs(s22 - delta * np.conj(s11)) + np.abs(s12 * s21))
    return {"K": K, "delta_abs": np.abs(delta), "mu": mu}


def _group_delay_ns(freqs_arr, s_vec):
    """由复数 S21 与频率数组算群时延 τ_g = -dφ/dω（单位 ns）；不足 2 点或无效点置 NaN。"""
    np = _np()
    freqs_arr = np.asarray(freqs_arr, dtype=float)
    s_vec = np.asarray(s_vec, dtype=complex)
    if s_vec.ndim != 1:
        return np.full(s_vec.shape, np.nan, dtype=float)
    out = np.full(len(s_vec), np.nan, dtype=float)
    if len(s_vec) < 2 or len(freqs_arr) != len(s_vec):
        return out
    valid = np.isfinite(freqs_arr) & np.isfinite(s_vec.real) & np.isfinite(s_vec.imag)
    idx = np.flatnonzero(valid)
    if idx.size < 2:
        return out
    f_v = freqs_arr[idx]
    s_v = s_vec[idx]
    phi = np.unwrap(np.angle(s_v))
    omega = 2.0 * np.pi * f_v
    with np.errstate(divide="ignore", invalid="ignore"):
        gd_s = -np.gradient(phi, omega)
    out[idx] = gd_s * 1e9
    return out


def _parse_band_hz(band):
    """把频段字典转成 ``(start_hz, stop_hz)``；无法解析返回 ``None``。"""
    if band is None:
        return None
    try:
        import design_job
        norm = design_job.normalize_band(band)
        if norm and "start_hz" in norm and "stop_hz" in norm:
            return float(norm["start_hz"]), float(norm["stop_hz"])
    except Exception:  # noqa: BLE001
        pass
    if isinstance(band, dict):
        lo = band.get("start_hz", band.get("start", band.get("f_start")))
        hi = band.get("stop_hz", band.get("stop", band.get("f_stop")))
        if lo is not None and hi is not None:
            try:
                lo_f, hi_f = float(lo), float(hi)
                if math.isfinite(lo_f) and math.isfinite(hi_f):
                    return (lo_f, hi_f) if lo_f <= hi_f else (hi_f, lo_f)
            except (TypeError, ValueError):
                pass
    return None


def phase_summary(result: dict, *, band: dict | None = None) -> dict:
    """提取二端口 S21 的相位与群时延摘要；单端口或数据不足时返回 ``{"available": False}``。

    ``result`` 支持 ``solve()`` 返回的字典（频率键 ``freqs_hz`` 或 ``freq``）；
    ``band`` 可选，给出时只统计落在 ``[start_hz, stop_hz]`` 内的频点。
    """
    np = _np()
    if not isinstance(result, dict) or "S" not in result:
        return {"available": False}
    S = np.asarray(result["S"], dtype=complex)
    if S.ndim != 3 or S.shape[1:] != (2, 2):
        return {"available": False}
    raw_freqs = result.get("freqs_hz")
    if raw_freqs is None:
        raw_freqs = result.get("freq")
    if raw_freqs is None:
        return {"available": False}
    freqs = np.atleast_1d(np.asarray(raw_freqs, dtype=float))
    if freqs.ndim != 1 or freqs.size == 0 or freqs.size != S.shape[0]:
        return {"available": False}

    s21 = S[:, 1, 0]
    valid = np.isfinite(freqs) & np.isfinite(s21.real) & np.isfinite(s21.imag)
    if band is not None:
        bounds = _parse_band_hz(band)
        if bounds is not None:
            lo_hz, hi_hz = bounds
            valid = valid & (freqs >= lo_hz) & (freqs <= hi_hz)
    if not np.any(valid):
        return {"available": False}

    freqs = freqs[valid]
    s21 = s21[valid]
    if freqs.size > 1 and np.any(np.diff(freqs) < 0):
        order = np.argsort(freqs)
        freqs = freqs[order]
        s21 = s21[order]

    phi_wrapped = np.angle(s21)
    phi_deg = np.degrees(phi_wrapped)
    phi_unwrapped = np.unwrap(phi_wrapped)
    delta_deg = float(np.degrees(phi_unwrapped[-1] - phi_unwrapped[0]))
    if delta_deg < -2.0:
        trend = "lag"
    elif delta_deg > 2.0:
        trend = "lead"
    else:
        trend = "flat"

    gd_mean = gd_min = gd_max = gd_flat = None
    if freqs.size >= 2:
        gd_ns = _group_delay_ns(freqs, s21)
        gd_finite = gd_ns[np.isfinite(gd_ns)]
        if gd_finite.size > 0:
            gd_mean = float(np.mean(gd_finite))
            gd_min = float(np.min(gd_finite))
            gd_max = float(np.max(gd_finite))
            gd_flat = float(gd_max - gd_min)

    return {
        "available": True,
        "s21_phase_deg_start": float(phi_deg[0]),
        "s21_phase_deg_stop": float(phi_deg[-1]),
        "s21_phase_deg_mid": float(phi_deg[len(phi_deg) // 2]),
        "s21_unwrapped_delta_deg": delta_deg,
        "phase_trend": trend,
        "group_delay_ns_mean": gd_mean,
        "group_delay_ns_min": gd_min,
        "group_delay_ns_max": gd_max,
        "group_delay_flatness_ns": gd_flat,
    }


def to_traces(result) -> dict:
    """把求解结果转成 ``design_metrics.normalize_traces`` 的输入形态。

    曲线名用 ADS 风格：``dB(S(i,j))``、``mag(S(i,j))``、``phase(S(i,j))`` /
    ``phase_deg(S(i,j))``（度）、``real(S(i,j))``、``imag(S(i,j))``；二端口另给
    ``gd_ns(S(2,1))``（群时延，ns）、``K``、``delta_abs``、``mu``。
    横轴单位固定为 Hz。
    """
    np = _np()
    S = np.asarray(result["S"])
    raw_freqs = result.get("freq")
    if raw_freqs is None:
        raw_freqs = result.get("freqs_hz")
    freqs_arr = np.asarray(raw_freqs, dtype=float)
    freqs = [float(v) for v in freqs_arr]
    n_port = S.shape[-1]
    traces = {}
    with np.errstate(divide="ignore", invalid="ignore"):
        for i in range(n_port):
            for j in range(n_port):
                value = S[..., i, j]
                name = f"S({i + 1},{j + 1})"
                phase_deg = np.degrees(np.angle(value))
                traces[f"dB({name})"] = _trace(freqs, f"dB({name})", 20.0 * np.log10(np.abs(value)), "dB")
                traces[f"mag({name})"] = _trace(freqs, f"mag({name})", np.abs(value), "")
                traces[f"phase({name})"] = _trace(freqs, f"phase({name})", phase_deg, "deg")
                traces[f"phase_deg({name})"] = _trace(freqs, f"phase_deg({name})", phase_deg, "deg")
                traces[f"real({name})"] = _trace(freqs, f"real({name})", value.real, "")
                traces[f"imag({name})"] = _trace(freqs, f"imag({name})", value.imag, "")
        if n_port == 2:
            traces["gd_ns(S(2,1))"] = _trace(freqs, "gd_ns(S(2,1))", _group_delay_ns(freqs_arr, S[..., 1, 0]), "ns")
            factors = stability(S)
            for key in ("K", "delta_abs", "mu"):
                traces[key] = _trace(freqs, key, np.real(factors[key]), "")
    return traces


def _trace(freqs, name, values, unit):
    np = _np()
    values = np.asarray(values, dtype=float)
    if values.ndim != 1:
        raise LinsolveError("to_traces 只接受单个电路的求解结果（批量结果请逐个转换）",
                            "bad_param")
    return {"x": list(freqs), "y": [None if not math.isfinite(v) else v for v in values.tolist()],
            "x_name": "freq", "y_name": name, "x_unit": "Hz", "y_unit": unit,
            "truncated": False, "source": "linsolve"}


def evaluate_metrics(result, metrics, band=None, options=None) -> dict:
    """用与真实仿真完全相同的口径评估求解结果（直接转调 ``design_metrics.evaluate``）。"""
    import design_metrics
    traces = design_metrics.normalize_traces(to_traces(result))
    return design_metrics.evaluate(traces, metrics, band, options=options)

