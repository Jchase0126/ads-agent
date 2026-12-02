# -*- coding: utf-8 -*-
"""物理极限闭式计算（PLAN 迭代 3 "物理极限"项）。

纯标准库；``numpy``（经 ``linsolve``）只在 ``max_available_gain`` 实际执行时
才被间接导入（与 ``rf_invariants`` 的懒加载口径一致），顶部不 import numpy。

提供三组教科书闭式物理极限：

1. Bode-Fano 匹配极限（``bode_fano_limit`` / ``max_fractional_bw``）
   ---------------------------------------------------------------
   理想无耗匹配网络 + 带内等纹波（|Γ| = const）假设下，单一电抗 + 电阻负载
   在带内能达到的理论最小反射系数。四种负载形态（R 单位 Ω，C 单位 F，L 单位 H）：

   * 并联 RC：∫₀^∞ ln(1/|Γ(ω)|) dω ≤ π/(2RC)
     → 带内 |Γ|_min = exp( −π / (2·R·C·Δω) )，Δω = ω_hi − ω_lo
   * 串联 RL：∫₀^∞ ln(1/|Γ(ω)|) dω ≤ πR/(2L)
     → 带内 |Γ|_min = exp( −π·R / (2·L·Δω) )
     （对偶关系：串联 RL 的特征频率 R/L 对应并联 RC 的 1/(RC)，
       即 "1/(RC)" ↔ "R/L" 互换后同式）
   * 串联 RC：∫₀^∞ ln(1/|Γ(ω)|) dω/ω² ≤ π·R·C/2
     → 带内 |Γ|_min = exp( −(π·R·C/2) / (1/ω_lo − 1/ω_hi) )
   * 并联 RL：∫₀^∞ ln(1/|Γ(ω)|) dω/ω² ≤ π·L/(2·R)
     → 带内 |Γ|_min = exp( −(π·L/(2·R)) / (1/ω_lo − 1/ω_hi) )

   出处：Pozar《Microwave Engineering》§5.6 "Bode-Fano Criterion"（四种负载
   界限图 5.28 与式 (5.28)–(5.31)/(5.71)–(5.74)，不同版本次号略有差异，式形
   一致）；Collin《Antennas and Radio Wave Propagation》Bode-Fano 一节；原始
   文献 H.W. Bode (1945)、R.M. Fano (1950)。ω² 加权两式由 plain 加权两式经
   ω → 1/ω 精确对偶得到（无损网络类在频率倒置下不变、|Γ| 逐点不变），常数
   与四式自洽（L→∞ / C→∞ 时负载退化为纯电阻 → 界限发散；L→0 / C→0 时纯电
   抗 → 界限归零）。

   反向接口 ``max_fractional_bw(load_kind, r, c_or_l, gamma_max, f0_hz=None)``：
   由允许的 |Γ|_max 反解最大可达带宽。plain 类（并联 RC/串联 RL）给出绝对
   Δω 上限，与中心频率无关；ω² 类（串联 RC/并联 RL）的最优带宽取决于中心
   频率，必须给 f0_hz（带内算术中心），此时约束
   Δω/(ω₀² − (Δω/2)²) ≤ K/ln(1/|Γ|_max) 精确解二次方程。

2. 滤波器阶数与衰减（``filter_attenuation_db`` / ``best_order``）
   -------------------------------------------------------------
   * butterworth：A(Ω) = 10·log10(1 + Ω^(2n))
     （Pozar《Microwave Engineering》§8.3 Butterworth 响应）
   * chebyshev（I 型）：ε = sqrt(10^(ripple_db/10) − 1)，
     Ω ≥ 1 时 A(Ω) = 10·log10(1 + ε²·cosh(n·arccosh Ω)²)，
     Ω < 1 时 T_n(Ω) = cos(n·arccos Ω)（带内等纹波区）。
     （Pozar《Microwave Engineering》§8.4 Chebyshev 响应）
   * ``best_order``：从 n = 1 起向上找满足 A(n) ≥ 要求衰减的最小整数阶。

3. 增益上限（``max_available_gain``）
   ----------------------------------
   二端口逐频点算稳定因子 K（``linsolve.stability``）、MSG 与 MAG：
   * K ≥ 1（无条件稳定）：MAG = (|S21|/|S12|)·(K − sqrt(K²−1))，
     此时 ``mag_db`` 有值、``msg_db`` 为 None；
   * K < 1（潜在不稳定）：MSG = |S21|/|S12|，
     此时 ``msg_db`` 有值、``mag_db`` 为 None（MAG 无定义）。
   输入二选一：Touchstone s2p 路径（``linsolve.parse_touchstone``，可选
   ``freqs_hz`` 用 ``interp_touchstone`` 插值）或 FET3 参数字典
   （gm/gds/cgs/cgd/cds/tau，SI 单位；此时必须给 ``freqs_hz``，内部组装只有
   FET3 + 两端口的 IR 用 ``linsolve.solve`` 求解）。
   K 计算失败（非有限）或 |S12| = 0 的频点三项置 None，原因记入
   ``summary["reasons"]``。

边界：全部为闭式理论极限/教科书响应，不给出匹配网络综合、不含噪声与非线性、
不做签核（达标与否以 ADS 仿真为准）；Bode-Fano 假设无耗互易网络与带内等纹波
最优解，实际网络只能逼近不能达到。
"""

from __future__ import annotations

import math

__all__ = [
    "BODE_FANO_FORMULAS",
    "LOAD_KINDS",
    "bode_fano_limit",
    "max_fractional_bw",
    "filter_attenuation_db",
    "best_order",
    "max_available_gain",
    "bode_fano_limit_handler",
    "max_fractional_bw_handler",
    "filter_attenuation_handler",
    "best_order_handler",
    "max_available_gain_handler",
]

_TWO_PI = 2.0 * math.pi

#: Bode-Fano 四种负载形态（c_or_l：rc 形态取 C（F），rl 形态取 L（H））
LOAD_KINDS = ("series_rc", "parallel_rc", "series_rl", "parallel_rl")

#: 逐条公式说明（机器可读，供解释卡/测试对拍引用）
BODE_FANO_FORMULAS = {
    "parallel_rc": {
        "criterion": "∫_B ln(1/|Γ|) dω ≤ π/(2RC)",
        "gamma_min": "|Γ|_min = exp(−π/(2·R·C·Δω))",
        "weight": "dω",
        "source": "Pozar《Microwave Engineering》§5.6 图 5.28 / 式 (5.28)-(5.31) 视版本",
    },
    "series_rl": {
        "criterion": "∫_B ln(1/|Γ|) dω ≤ πR/(2L)",
        "gamma_min": "|Γ|_min = exp(−π·R/(2·L·Δω))",
        "weight": "dω",
        "source": "Pozar §5.6；对偶：特征频率 R/L ↔ 1/(RC) 同式",
    },
    "series_rc": {
        "criterion": "∫_B ln(1/|Γ|) dω/ω² ≤ π·R·C/2",
        "gamma_min": "|Γ|_min = exp(−(π·R·C/2)/(1/ω_lo − 1/ω_hi))",
        "weight": "dω/ω²",
        "source": "Pozar §5.6；ω→1/ω 精确对偶",
    },
    "parallel_rl": {
        "criterion": "∫_B ln(1/|Γ|) dω/ω² ≤ π·L/(2R)",
        "gamma_min": "|Γ|_min = exp(−(π·L/(2·R))/(1/ω_lo − 1/ω_hi))",
        "weight": "dω/ω²",
        "source": "Pozar §5.6；ω→1/ω 精确对偶",
    },
}

_FREQ_UNIT_SCALE = {
    "": 1.0,
    "hz": 1.0,
    "hertz": 1.0,
    "khz": 1e3,
    "mhz": 1e6,
    "ghz": 1e9,
    "thz": 1e12,
}

# ---------------------------------------------------------------------------
# 通用校验（风格对齐 rf_invariants：ValueError + 中文文案）
# ---------------------------------------------------------------------------

def _is_finite_number(v) -> bool:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    try:
        return math.isfinite(float(v))
    except (OverflowError, TypeError, ValueError):
        return False


def _normalize_band_hz(band) -> tuple[float, float]:
    """接受灵活的 band 字典/二元组，返回 ``(f_low_hz, f_high_hz)``。

    支持 ``{"start_hz","stop_hz"}``、``{"f_low","f_high"}``、
    ``{"f_start","f_stop"}``、``{"start","stop","unit"}`` 以及 ``(lo, hi)``
    二元组；思路与 ``rf_invariants._normalize_band_hz`` 一致（独立实现，
    不改它）。
    """
    if isinstance(band, (list, tuple)) and len(band) == 2:
        a, b = band
        if _is_finite_number(a) and _is_finite_number(b):
            lo, hi = float(a), float(b)
            if lo > 0 and hi >= lo:
                return lo, hi
        raise ValueError(f"无效的 band 二元组：{band!r}")

    if not isinstance(band, dict):
        raise ValueError(f"band 必须是字典（如 {{'start_hz': ..., 'stop_hz': ...}}），实际为 {band!r}")

    if "start_hz" in band and "stop_hz" in band:
        lo, hi = band["start_hz"], band["stop_hz"]
        if not (_is_finite_number(lo) and _is_finite_number(hi)):
            raise ValueError(f"band 的 start_hz/stop_hz 非法：{band!r}")
        lo_f, hi_f = float(lo), float(hi)
    elif "f_low" in band and "f_high" in band:
        lo, hi = band["f_low"], band["f_high"]
        if not (_is_finite_number(lo) and _is_finite_number(hi)):
            raise ValueError(f"band 的 f_low/f_high 非法：{band!r}")
        lo_f, hi_f = float(lo), float(hi)
    elif "f_start" in band and "f_stop" in band:
        lo, hi = band["f_start"], band["f_stop"]
        if not (_is_finite_number(lo) and _is_finite_number(hi)):
            raise ValueError(f"band 的 f_start/f_stop 非法：{band!r}")
        lo_f, hi_f = float(lo), float(hi)
    elif "start" in band and "stop" in band:
        lo, hi = band["start"], band["stop"]
        if not (_is_finite_number(lo) and _is_finite_number(hi)):
            raise ValueError(f"band 的 start/stop 非法：{band!r}")
        unit = str(band.get("unit") or "Hz").strip().lower()
        scale = _FREQ_UNIT_SCALE.get(unit)
        if scale is None:
            raise ValueError(f"band 的频率单位无法识别：{band.get('unit')!r}")
        lo_f, hi_f = float(lo) * scale, float(hi) * scale
    else:
        raise ValueError(f"band 必须提供 start_hz/stop_hz 或 start/stop/unit，实际为 {band!r}")

    if not (lo_f > 0.0 and hi_f >= lo_f and math.isfinite(lo_f) and math.isfinite(hi_f)):
        raise ValueError(f"band 要求 0 < f_low <= f_high，实际为 [{lo_f}, {hi_f}] Hz")
    return lo_f, hi_f


def _positive(msg: str, *values: float) -> tuple[float, ...]:
    out = []
    for v in values:
        if not _is_finite_number(v) or float(v) <= 0.0:
            raise ValueError(f"{msg}，实际为 {v!r}")
        out.append(float(v))
    return tuple(out)


def _normalize_freqs_hz(freqs_hz) -> list[float]:
    if freqs_hz is None:
        raise ValueError("freqs_hz 不能为空")
    if isinstance(freqs_hz, (int, float)) and not isinstance(freqs_hz, bool):
        freqs_hz = [freqs_hz]
    if not isinstance(freqs_hz, (list, tuple)) or not freqs_hz:
        raise ValueError("freqs_hz 必须是非空的数值列表")
    out = []
    for f in freqs_hz:
        if not _is_finite_number(f) or float(f) <= 0.0:
            raise ValueError(f"freqs_hz 必须是正的有限数，实际为 {f!r}")
        out.append(float(f))
    return out


# ---------------------------------------------------------------------------
# 1. Bode-Fano 匹配极限
# ---------------------------------------------------------------------------

def _bf_constant(load_kind: str, r: float, c_or_l: float) -> tuple[float, str]:
    """返回 (判据常数 K, 加权类别)。plain 类：∫ln(1/|Γ|)dω ≤ K；ω² 类：∫ln(1/|Γ|)dω/ω² ≤ K。"""
    if load_kind == "parallel_rc":
        return math.pi / (2.0 * r * c_or_l), "plain"
    if load_kind == "series_rl":
        return math.pi * r / (2.0 * c_or_l), "plain"
    if load_kind == "series_rc":
        return math.pi * r * c_or_l / 2.0, "omega2"
    if load_kind == "parallel_rl":
        return math.pi * c_or_l / (2.0 * r), "omega2"
    raise ValueError(
        f"load_kind 必须是 {'/'.join(LOAD_KINDS)} 之一，实际为 {load_kind!r}"
    )


def _bf_validate(load_kind, r, c_or_l):
    if not isinstance(load_kind, str) or load_kind not in LOAD_KINDS:
        raise ValueError(
            f"load_kind 必须是 {'/'.join(LOAD_KINDS)} 之一，实际为 {load_kind!r}"
        )
    r_f, x_f = _positive(f"{load_kind} 的 R（Ω）与 C/L（SI 单位）必须是正的有限数", r, c_or_l)
    return r_f, x_f


def bode_fano_limit(load_kind: str, r: float, c_or_l: float, band) -> dict:
    """给定带内 [f_low, f_high] 的 Bode-Fano 理论最小可达 |Γ|（等纹波假设）。

    ``band`` 见 :func:`_normalize_band_hz`；R 单位 Ω，C 单位 F，L 单位 H。
    返回 ``{"ok", "load_kind", "weight", "band_hz", "delta_omega",
    "criterion_constant", "gamma_min", "gamma_min_db", "formula", "source"}``。
    """
    r_f, x_f = _bf_validate(load_kind, r, c_or_l)
    f_low, f_high = _normalize_band_hz(band)
    k_const, weight = _bf_constant(load_kind, r_f, x_f)
    w_lo, w_hi = _TWO_PI * f_low, _TWO_PI * f_high
    delta_w = w_hi - w_lo
    if weight == "plain":
        gamma = math.exp(-k_const / delta_w)
        integral = delta_w
    else:
        # ω² 加权：∫_B dω/ω² = 1/ω_lo − 1/ω_hi
        integral = 1.0 / w_lo - 1.0 / w_hi
        gamma = math.exp(-k_const / integral)
    formula = BODE_FANO_FORMULAS[load_kind]
    return {
        "ok": True,
        "load_kind": load_kind,
        "weight": weight,
        "r_ohm": r_f,
        "c_or_l": x_f,
        "band_hz": [f_low, f_high],
        "delta_omega": delta_w,
        "criterion_constant": k_const,
        "band_integral": integral,
        "gamma_min": gamma,
        "gamma_min_db": 20.0 * math.log10(gamma) if gamma > 0 else -math.inf,
        "formula": formula["gamma_min"],
        "source": formula["source"],
    }


def max_fractional_bw(load_kind: str, r: float, c_or_l: float, gamma_max: float,
                      f0_hz: float | None = None) -> dict:
    """由允许的 |Γ|_max 反解最大可达带宽（Bode-Fano 界限的逆问题）。

    plain 类（并联 RC / 串联 RL）：Δω_max = K / ln(1/|Γ|_max)，是绝对带宽
    上限，与中心频率无关；给 ``f0_hz`` 时另给出分数带宽 Δf/f0 与对称带。

    ω² 类（串联 RC / 并联 RL）：最优带宽取决于带内算术中心 ω₀，必须给
    ``f0_hz``；约束 Δω/(ω₀² − (Δω/2)²) = K/ln(1/|Γ|_max) 解二次方程
    D·Δω²/4 + Δω − D·ω₀² = 0 取正根。
    """
    r_f, x_f = _bf_validate(load_kind, r, c_or_l)
    if not _is_finite_number(gamma_max) or not (0.0 < float(gamma_max) < 1.0):
        raise ValueError(f"gamma_max 必须在开区间 (0, 1) 内，实际为 {gamma_max!r}")
    gamma_max = float(gamma_max)
    k_const, weight = _bf_constant(load_kind, r_f, x_f)
    d_max = k_const / math.log(1.0 / gamma_max)  # 允许的带积分上限（s 或 1/s）

    f0 = None
    if f0_hz is not None:
        if not _is_finite_number(f0_hz) or float(f0_hz) <= 0.0:
            raise ValueError(f"f0_hz 必须是正的有限数，实际为 {f0_hz!r}")
        f0 = float(f0_hz)

    if weight == "plain":
        delta_w = d_max
        band_max = None
        frac = None
        if f0 is not None:
            w0 = _TWO_PI * f0
            if w0 - delta_w / 2.0 <= 0:
                raise ValueError(
                    f"反解出的带宽 Δf={delta_w / _TWO_PI:.4g} Hz 超过中心频率 f0={f0:.4g} Hz 的两倍，对称带无物理意义"
                )
            band_max = [f0 - delta_w / _TWO_PI / 2.0, f0 + delta_w / _TWO_PI / 2.0]
            frac = delta_w / w0
    else:
        if f0 is None:
            raise ValueError(
                "ω² 加权形态（串联 RC / 并联 RL）的最优带宽取决于中心频率，必须提供 f0_hz"
            )
        w0 = _TWO_PI * f0
        # D·Δω²/4 + Δω − D·ω₀² = 0 的正根
        delta_w = (math.sqrt(1.0 + (d_max * w0) ** 2) - 1.0) * 2.0 / d_max
        if w0 - delta_w / 2.0 <= 0:
            raise ValueError(
                f"反解出的带宽 Δf={delta_w / _TWO_PI:.4g} Hz 超过中心频率 f0={f0:.4g} Hz 的两倍，对称带无物理意义"
            )
        band_max = [f0 - delta_w / _TWO_PI / 2.0, f0 + delta_w / _TWO_PI / 2.0]
        frac = delta_w / w0

    out = {
        "ok": True,
        "load_kind": load_kind,
        "weight": weight,
        "r_ohm": r_f,
        "c_or_l": x_f,
        "gamma_max": gamma_max,
        "criterion_constant": k_const,
        "delta_omega_max": delta_w,
        "delta_f_max_hz": delta_w / _TWO_PI,
        "f0_hz": f0,
        "fractional_bw": frac,
        "band_max_hz": band_max,
    }
    return out


def bode_fano_limit_handler(args: dict | None = None) -> dict:
    """工具处理器包装 :func:`bode_fano_limit`。"""
    args = dict(args or {})
    try:
        band = args.get("band")
        if band is None:
            raise ValueError("缺少必填参数：band")
        return bode_fano_limit(
            args.get("load_kind"), args.get("r"), args.get("c_or_l"), band
        )
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}


def max_fractional_bw_handler(args: dict | None = None) -> dict:
    """工具处理器包装 :func:`max_fractional_bw`。"""
    args = dict(args or {})
    try:
        if args.get("gamma_max") is None:
            raise ValueError("缺少必填参数：gamma_max")
        return max_fractional_bw(
            args.get("load_kind"), args.get("r"), args.get("c_or_l"),
            args.get("gamma_max"), args.get("f0_hz"),
        )
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}


# ---------------------------------------------------------------------------
# 2. 滤波器阶数与衰减
# ---------------------------------------------------------------------------

_RESPONSES = ("butterworth", "chebyshev")


def _tchebyshev(n: int, omega: float) -> float:
    """n 阶切比雪夫多项式 T_n(Ω)：Ω ≥ 1 用 cosh(n·arccosh Ω)，Ω < 1 用 cos 形。"""
    if omega >= 1.0:
        return math.cosh(n * math.acosh(omega))
    return math.cos(n * math.acos(omega))


def _validate_response_order_omega(response, order, omega_ratio, ripple_db=None):
    if not isinstance(response, str) or response.strip().lower() not in _RESPONSES:
        raise ValueError(
            f"response 只支持 {'/'.join(_RESPONSES)}，实际为 {response!r}"
        )
    response = response.strip().lower()
    if isinstance(order, bool) or not isinstance(order, (int, float)) or \
            not _is_finite_number(order) or int(order) < 1:
        raise ValueError(f"order 必须是 ≥ 1 的整数，实际为 {order!r}")
    order = int(order)
    if not _is_finite_number(omega_ratio) or float(omega_ratio) <= 0.0:
        raise ValueError(f"omega_ratio 必须是正的有限数，实际为 {omega_ratio!r}")
    omega_ratio = float(omega_ratio)
    if ripple_db is not None:
        if not _is_finite_number(ripple_db) or float(ripple_db) <= 0.0:
            raise ValueError(f"ripple_db 必须是正的有限数（切比雪夫等纹波宽度），实际为 {ripple_db!r}")
        ripple_db = float(ripple_db)
    return response, order, omega_ratio, ripple_db


def filter_attenuation_db(response: str, order: int, omega_ratio: float,
                          ripple_db: float = 0.1) -> float:
    """归一化低通原型在 Ω = omega_ratio 处的衰减（dB）。

    * butterworth：A = 10·log10(1 + Ω^(2n))；
    * chebyshev（I 型）：ε = sqrt(10^(ripple_db/10) − 1)，
      A = 10·log10(1 + ε²·T_n(Ω)²)，Ω ≥ 1 时 T_n = cosh(n·arccosh Ω)。
    """
    response, order, omega_ratio, ripple_db = _validate_response_order_omega(
        response, order, omega_ratio, ripple_db if response.strip().lower() == "chebyshev" else None
    )
    if response == "butterworth":
        return 10.0 * math.log10(1.0 + omega_ratio ** (2 * order))
    eps2 = 10.0 ** (ripple_db / 10.0) - 1.0  # ε²
    t_n = _tchebyshev(order, omega_ratio)
    return 10.0 * math.log10(1.0 + eps2 * t_n * t_n)


def best_order(response: str, attenuation_db: float, omega_ratio: float,
               ripple_db: float = 0.1) -> int:
    """满足衰减要求的最小整数阶（从 n = 1 起向上找，单调递增必收敛）。

    巴特沃斯/切比雪夫衰减对 n 单调递增（Ω > 1 时），找不到（>64 阶）即抛
    ValueError。
    """
    response, order_unused, omega_ratio, ripple_db = _validate_response_order_omega(
        response, 1, omega_ratio, ripple_db if response.strip().lower() == "chebyshev" else None
    )
    if not _is_finite_number(attenuation_db) or float(attenuation_db) < 0.0:
        raise ValueError(f"attenuation_db 必须是非负有限数，实际为 {attenuation_db!r}")
    attenuation_db = float(attenuation_db)
    for n in range(1, 65):
        if filter_attenuation_db(response, n, omega_ratio, ripple_db) >= attenuation_db:
            return n
    raise ValueError(
        f"{response} 原型在 Ω={omega_ratio} 处 64 阶仍达不到 {attenuation_db} dB，参数不合理"
    )


def filter_attenuation_handler(args: dict | None = None) -> dict:
    """工具处理器包装 :func:`filter_attenuation_db`。"""
    args = dict(args or {})
    try:
        if args.get("omega_ratio") is None:
            raise ValueError("缺少必填参数：omega_ratio")
        a_db = filter_attenuation_db(
            args.get("response") or "butterworth",
            args.get("order", 1),
            args.get("omega_ratio"),
            args.get("ripple_db", 0.1),
        )
        return {"ok": True, "attenuation_db": a_db}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}


def best_order_handler(args: dict | None = None) -> dict:
    """工具处理器包装 :func:`best_order`。"""
    args = dict(args or {})
    try:
        if args.get("attenuation_db") is None:
            raise ValueError("缺少必填参数：attenuation_db")
        n = best_order(
            args.get("response") or "butterworth",
            args.get("attenuation_db"),
            args.get("omega_ratio"),
            args.get("ripple_db", 0.1),
        )
        return {"ok": True, "order": n}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}


# ---------------------------------------------------------------------------
# 3. 增益上限（MAG / MSG）
# ---------------------------------------------------------------------------

def _fet_ir(params: dict) -> dict:
    """组装只有 FET3 + 两端口的最小 IR（P1=栅、P2=漏、源接地）。"""
    if not isinstance(params, dict):
        raise ValueError(f"fet_params 必须是字典，实际为 {type(params).__name__}")
    if not _is_finite_number(params.get("gm")) or float(params["gm"]) <= 0.0:
        raise ValueError(f"fet_params.gm（跨导，S）必须是正的有限数，实际为 {params.get('gm')!r}")
    cleaned = {"gm": float(params["gm"])}
    for key in ("gds", "cgs", "cgd", "cds", "tau"):
        v = params.get(key, 0.0)
        if not _is_finite_number(v) or float(v) < 0.0:
            raise ValueError(f"fet_params.{key} 必须是非负有限数，实际为 {v!r}")
        cleaned[key] = float(v)
    return {
        "schema": "ads-agent-circuit-linear",
        "schema_version": "0.1",
        "ports": [
            {"num": 1, "node": "P1"},
            {"num": 2, "node": "P2"},
        ],
        "elements": [
            {"id": "Q1", "kind": "FET3", "nodes": ["P1", "P2", "0"], "params": cleaned},
        ],
    }


def max_available_gain(s2p_file=None, freqs_hz=None, fet_params=None) -> dict:
    """逐频点计算二端口的最大可达增益上限（K、MSG、MAG）。

    接口约定：K ≥ 1 时 ``mag_db`` = (|S21|/|S12|)·(K − √(K²−1)) 的 dB 值、
    ``msg_db`` = None；K < 1 时 ``msg_db`` = |S21|/|S12| 的 dB 值、
    ``mag_db`` = None。K 非有限或 |S12| = 0 的频点 k/msg_db/mag_db 全为
    None，原因写入该点 ``reason`` 并汇总到 ``summary["reasons"]``。
    """
    import linsolve  # 懒加载：只有本函数真正需要 numpy

    if (s2p_file is None) == (fet_params is None):
        raise ValueError("s2p_file 与 fet_params 必须二选一（恰好给一个）")

    if fet_params is not None:
        freqs = _normalize_freqs_hz(freqs_hz)
        result = linsolve.solve(_fet_ir(fet_params), freqs)
        s_arr = result["S"]
        source = "fet3"
    else:
        ts = linsolve.parse_touchstone(s2p_file)
        if ts["nports"] != 2:
            raise ValueError(f"s2p_file 必须是二端口文件，实际 {ts['nports']} 端口")
        if freqs_hz is not None:
            freqs = _normalize_freqs_hz(freqs_hz)
            s_arr, _info = linsolve.interp_touchstone(ts, freqs)
        else:
            freqs = ts["freq"].tolist()
            s_arr = ts["S"]
        source = "s2p"

    stab = linsolve.stability(s_arr)
    k_list = stab["K"].real.tolist()
    d_list = stab["delta_abs"].real.tolist()

    points: list[dict] = []
    reasons: list[dict] = []
    for i, f_hz in enumerate(freqs):
        point = {"freq_hz": float(f_hz), "k": None, "delta_abs": None,
                 "msg_db": None, "mag_db": None, "gain_db": None, "gain_kind": None}
        k = float(k_list[i])
        d = float(d_list[i])
        s12 = abs(complex(s_arr[i][0][1]))
        s21 = abs(complex(s_arr[i][1][0]))
        if s12 == 0.0:
            reason = "|S12| = 0，MSG/MAG 无定义"
        elif not math.isfinite(k) or not math.isfinite(d):
            reason = "K/|Δ| 非有限（|S12|·|S21| 过小或网络奇异）"
        else:
            point["k"] = k
            point["delta_abs"] = d
            ratio = s21 / s12
            ratio_db = 20.0 * math.log10(ratio)
            if k >= 1.0:
                mag = ratio * (k - math.sqrt(max(k * k - 1.0, 0.0)))
                point["mag_db"] = 20.0 * math.log10(mag) if mag > 0 else -math.inf
                point["msg_db"] = None
                point["gain_db"] = point["mag_db"]
                point["gain_kind"] = "MAG"
            else:
                point["msg_db"] = ratio_db
                point["mag_db"] = None
                point["gain_db"] = ratio_db
                point["gain_kind"] = "MSG"
            points.append(point)
            continue
        point["reason"] = reason
        reasons.append({"index": i, "freq_hz": float(f_hz), "reason": reason})
        points.append(point)

    finite_k = [p["k"] for p in points if p["k"] is not None]
    finite_d = [p["delta_abs"] for p in points if p["delta_abs"] is not None]
    finite_mag = [p["mag_db"] for p in points if p["mag_db"] is not None]
    finite_msg = [p["msg_db"] for p in points if p["msg_db"] is not None]
    gains = [(p["gain_db"], p["gain_kind"], p["freq_hz"]) for p in points if p["gain_db"] is not None]
    best = max(gains, key=lambda item: item[0]) if gains else None
    summary = {
        "n_points": len(points),
        "k_min": min(finite_k) if finite_k else None,
        "k_max": max(finite_k) if finite_k else None,
        "delta_abs_max": max(finite_d) if finite_d else None,
        "msg_db_max": max(finite_msg) if finite_msg else None,
        "mag_db_max": max(finite_mag) if finite_mag else None,
        "best_gain_db": best[0] if best else None,
        "best_gain_kind": best[1] if best else None,
        "best_gain_freq_hz": best[2] if best else None,
        "n_failed": len(reasons),
        "reasons": reasons,
    }
    return {
        "ok": True,
        "source": source,
        "points": points,
        "summary": summary,
    }


def max_available_gain_handler(args: dict | None = None) -> dict:
    """工具处理器包装 :func:`max_available_gain`。"""
    args = dict(args or {})
    try:
        freqs = args.get("freqs_hz")
        return max_available_gain(
            s2p_file=args.get("s2p_file"),
            freqs_hz=freqs,
            fet_params=args.get("fet_params"),
        )
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}
