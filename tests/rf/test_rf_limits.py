# -*- coding: utf-8 -*-
"""Tests for backend/rf_limits.py（物理极限闭式计算）。

闭式对拍 ≥12 项：巴特沃斯/切比雪夫衰减硬锚点、Bode-Fano 四种负载形态精确
锚点与单调性、max_fractional_bw 往返反解、best_order 最小性、MAG/MSG 手算
对拍（FET3 与合成 s2p）。所有写死的常量都由闭式手工推演得到，中间量写在
注释里。
"""

from __future__ import annotations

import math
import os
import tempfile

from _harness import add_path, contains, eq, ok, raises, run

add_path("backend")

import linsolve  # noqa: E402
import rf_limits  # noqa: E402

TWO_PI = 2.0 * math.pi


def close(got, want, tol, msg=""):
    ok(abs(got - want) <= tol * max(1.0, abs(want)),
       f"{msg or '数值不符'}：got={got!r} want={want!r} tol={tol!r}")


# ---------------------------------------------------------------------------
# 一、滤波器衰减闭式
# ---------------------------------------------------------------------------

def test_butterworth_anchor_n3_omega2():
    # A = 10·log10(1 + Ω^(2n)) = 10·log10(1 + 2^6) = 10·log10(65)
    # 精确值 18.129133566428553 dB（≈18.1291；任务原文 18.1308 为笔误，以
    # 10·log10(65) 的精确值为准写死）
    got = rf_limits.filter_attenuation_db("butterworth", 3, 2.0)
    close(got, 10.0 * math.log10(65), 1e-12, "butterworth n=3 Ω=2")
    close(got, 18.129133566428553, 1e-12, "butterworth n=3 Ω=2 硬锚点")


def test_butterworth_basics():
    # Ω = 1 是 3 dB 点：10·log10(2)
    close(rf_limits.filter_attenuation_db("butterworth", 5, 1.0),
          10.0 * math.log10(2.0), 1e-12, "butterworth Ω=1 → 3.0103 dB")
    # n=2、Ω=2：10·log10(1 + 2^4) = 10·log10(17) = 12.30448921378274
    close(rf_limits.filter_attenuation_db("butterworth", 2, 2.0),
          10.0 * math.log10(17.0), 1e-12, "butterworth n=2 Ω=2")
    # 阶数与频率单调
    seq = [rf_limits.filter_attenuation_db("butterworth", 3, w) for w in (1.0, 1.5, 2.0, 3.0)]
    ok(seq == sorted(seq), f"衰减应随 Ω 单调递增：{seq}")
    seq_n = [rf_limits.filter_attenuation_db("butterworth", n, 2.0) for n in (1, 2, 3, 4)]
    ok(seq_n == sorted(seq_n), f"衰减应随 n 单调递增：{seq_n}")


def test_chebyshev_anchor_n3_omega2():
    # 切比雪夫 0.1 dB 纹波 n=3、Ω=2，手算中间量：
    #   ε² = 10^(0.1/10) − 1 = 10^0.01 − 1 = 0.0232929922807541
    #   T3(2) = cosh(3·arccosh 2) = 4·cosh³x − 3·cosh x（cosh x = 2）= 4·8 − 6 = 26
    #   A = 10·log10(1 + ε²·26²) = 10·log10(1 + 0.0232930·676)
    #     = 10·log10(16.7460631…) = 12.239127150660972 dB
    t3 = math.cosh(3.0 * math.acosh(2.0))
    close(t3, 26.0, 1e-12, "T3(2) = 26")
    eps2 = 10.0 ** 0.01 - 1.0
    close(eps2, 0.0232929922807541, 1e-12, "ε² = 10^0.01 − 1")
    got = rf_limits.filter_attenuation_db("chebyshev", 3, 2.0, ripple_db=0.1)
    close(got, 10.0 * math.log10(1.0 + eps2 * 26.0 * 26.0), 1e-12, "chebyshev 闭式对拍")
    close(got, 12.239127150660972, 1e-9, "chebyshev n=3 Ω=2 硬锚点")


def test_chebyshev_ripple_band_and_validation():
    # Ω = 1 处切比雪夫恰好 = 纹波宽度：A = 10·log10(1 + ε²) = ripple_db（任意 n）
    for n in (1, 2, 3, 5):
        close(rf_limits.filter_attenuation_db("chebyshev", n, 1.0, ripple_db=0.1),
              0.1, 1e-9, f"chebyshev Ω=1 应等于纹波 0.1 dB（n={n}）")
    # Ω < 1（带内等纹波区，T_n = cos(n·arccos Ω)）：0 < A < 纹波宽
    a_half = rf_limits.filter_attenuation_db("chebyshev", 3, 0.5, ripple_db=0.1)
    ok(0.0 <= a_half < 0.1, f"带内衰减应小于纹波宽度：{a_half}")
    # Ω = 2 时 n=2 为 3.307 dB、n=4 为 23.427 dB（T2(2)=7、T4(2)=8·16−8·4+1=97）
    eps2 = 10.0 ** 0.01 - 1.0
    close(rf_limits.filter_attenuation_db("chebyshev", 2, 2.0),
          10.0 * math.log10(1.0 + eps2 * 49.0), 1e-12, "chebyshev n=2（T2=7）")
    close(rf_limits.filter_attenuation_db("chebyshev", 4, 2.0),
          10.0 * math.log10(1.0 + eps2 * 97.0 ** 2), 1e-12, "chebyshev n=4（T4=97）")
    # 非法输入
    raises(ValueError, lambda: rf_limits.filter_attenuation_db("bessel", 3, 2.0), "非法 response")
    raises(ValueError, lambda: rf_limits.filter_attenuation_db("chebyshev", 3, 2.0, ripple_db=0.0),
           "ripple_db 必须 > 0")
    raises(ValueError, lambda: rf_limits.filter_attenuation_db("butterworth", 0, 2.0), "order 必须 ≥ 1")
    raises(ValueError, lambda: rf_limits.filter_attenuation_db("butterworth", 3, 0.0), "Ω 必须 > 0")


def test_filter_handlers_ok_and_error():
    good = rf_limits.filter_attenuation_handler({"response": "butterworth", "order": 3,
                                                 "omega_ratio": 2.0})
    eq(good.get("ok"), True, f"handler 应成功：{good}")
    close(good["attenuation_db"], 10.0 * math.log10(65.0), 1e-12, "handler 透传衰减值")
    bad = rf_limits.filter_attenuation_handler({"response": "nope", "omega_ratio": 2.0})
    ok("error" in bad, f"handler 应返回 error：{bad}")
    missing = rf_limits.filter_attenuation_handler({"response": "butterworth"})
    ok("error" in missing, f"缺 Ω 应返回 error：{missing}")
    order = rf_limits.best_order_handler({"response": "chebyshev", "attenuation_db": 10.0,
                                          "omega_ratio": 2.0, "ripple_db": 0.1})
    eq(order.get("ok"), True, f"best_order handler 应成功：{order}")
    eq(order.get("order"), 3, "chebyshev 10 dB @Ω2 应为 3 阶")


# ---------------------------------------------------------------------------
# 二、Bode-Fano 匹配极限
# ---------------------------------------------------------------------------

def test_bode_fano_parallel_rc_exact_anchor():
    # R=50 Ω、C=2 pF、Δf=1 GHz @ f0=2 GHz（band 1.5–2.5 GHz）：
    # Δω = 2π·1e9；2·R·C·Δω = 2·50·2e-12·2π·1e9 = 0.4π
    # → 指数 π/(2RCΔω) = π/(0.4π) = 2.5（精确），|Γ|_min = e^−2.5 = 0.0820849986238988
    res = rf_limits.bode_fano_limit("parallel_rc", 50.0, 2e-12,
                                    {"start": 1.5, "stop": 2.5, "unit": "GHz"})
    eq(res["ok"], True, f"应成功：{res}")
    eq(res["weight"], "plain", "并联 RC 应为 plain dω 加权")
    close(res["criterion_constant"], math.pi / (2.0 * 50.0 * 2e-12), 1e-15, "判据常数 π/(2RC)")
    close(res["delta_omega"], TWO_PI * 1e9, 1e-6, "Δω")
    close(res["gamma_min"], math.exp(-2.5), 1e-15, "指数恰为 2.5")
    close(res["gamma_min"], 0.0820849986238988, 1e-12, "并联 RC 硬锚点 e^−2.5")
    close(res["gamma_min_db"], 20.0 * math.log10(0.0820849986238988), 1e-12, "dB 值")
    ok(res["formula"] and res["source"], "应带公式与出处说明")


def test_bode_fano_band_monotonicity_two_widths():
    # 同一负载（R=50, C=2pF）两组带宽比较（plain 类只看 Δf，与中心无关）：
    # Δf=3.8 GHz（band 0.1–3.9 GHz）→ 指数 −2.5·(1/3.8) = −25/38 = −0.6578947…
    #   |Γ| = e^−(25/38) = 0.5179405887454284（Δω→∞ 方向，|Γ|→1）
    # Δf=0.25 GHz（band 1.875–2.125 GHz）→ 指数 −2.5·(1/0.25) = −10
    #   |Γ| = e^−10 = 4.5399929762484854e-05（Δω→0 方向，|Γ|→0）
    def gamma_at(f_lo, f_hi):
        return rf_limits.bode_fano_limit(
            "parallel_rc", 50.0, 2e-12, {"start_hz": f_lo, "stop_hz": f_hi})["gamma_min"]

    g_wide = gamma_at(0.1e9, 3.9e9)
    g_base = gamma_at(1.5e9, 2.5e9)
    g_narrow = gamma_at(1.875e9, 2.125e9)
    close(g_wide, 0.5179405887454284, 1e-12, "宽带 γ=e^−(25/38)")
    close(g_narrow, 4.5399929762484854e-05, 1e-12, "窄带 γ=e^−10")
    ok(g_narrow < g_base < g_wide < 1.0,
       f"带宽越宽 |Γ|_min 越接近 1：{g_narrow} < {g_base} < {g_wide}")


def test_bode_fano_series_rl_duality():
    # 串联 RL 与并联 RC 同式（对偶：1/(RC) ↔ R/L）：
    # R=25 Ω、L=2 nH、Δf=1 GHz：指数 = πR/(2L·Δω) = 25π/(2·2e-9·2π·1e9) = 25/8 = 3.125
    #   |Γ|_min = e^−3.125 = 0.04393693362340742
    res = rf_limits.bode_fano_limit("series_rl", 25.0, 2e-9,
                                    {"start": 1.5, "stop": 2.5, "unit": "GHz"})
    close(res["criterion_constant"], math.pi * 25.0 / (2.0 * 2e-9), 1e-15, "πR/(2L)")
    close(res["gamma_min"], math.exp(-3.125), 1e-15, "串联 RL 指数恰为 3.125")
    close(res["gamma_min"], 0.04393693362340742, 1e-12, "串联 RL 硬锚点")


def test_bode_fano_omega2_class_series_rc():
    # ω² 加权类：串联 RC，R=10 Ω、C=5 pF、band 1–3 GHz（算术中心 2 GHz）
    # K = π·R·C/2 = π·10·5e-12/2 = 7.853981633974483e-11
    # ∫_B dω/ω² = 1/ω_lo − 1/ω_hi = 1.0610329539459689e-10
    # |Γ|_min = exp(−K/D) = 0.47700880455302586
    res = rf_limits.bode_fano_limit("series_rc", 10.0, 5e-12,
                                    {"start": 1.0, "stop": 3.0, "unit": "GHz"})
    eq(res["weight"], "omega2", "串联 RC 应为 ω² 加权")
    w_lo, w_hi = TWO_PI * 1e9, TWO_PI * 3e9
    d_int = 1.0 / w_lo - 1.0 / w_hi
    close(res["band_integral"], d_int, 1e-24, "∫_B dω/ω²")
    k_const = math.pi * 10.0 * 5e-12 / 2.0
    close(res["criterion_constant"], k_const, 1e-25, "K = πRC/2")
    close(res["gamma_min"], math.exp(-k_const / d_int), 1e-15, "串联 RC 闭式对拍")
    close(res["gamma_min"], 0.47700880455302586, 1e-12, "串联 RC 硬锚点")


def test_bode_fano_omega2_class_parallel_rl():
    # ω² 加权类：并联 RL，R=10 Ω、L=5 nH、band 1–3 GHz
    # K = π·L/(2R) = π·5e-9/20 = 7.853981633974483e-10（是串联 RC 的 10 倍）
    # → |Γ|_min = exp(−7.853981634e-10 / 1.061032954e-10) ≈ e^−7.4022，比串联 RC 更差
    res = rf_limits.bode_fano_limit("parallel_rl", 10.0, 5e-9,
                                    {"start": 1.0, "stop": 3.0, "unit": "GHz"})
    eq(res["weight"], "omega2", "并联 RL 应为 ω² 加权")
    k_const = math.pi * 5e-9 / (2.0 * 10.0)
    w_lo, w_hi = TWO_PI * 1e9, TWO_PI * 3e9
    d_int = 1.0 / w_lo - 1.0 / w_hi
    close(res["criterion_constant"], k_const, 1e-25, "K = πL/(2R)")
    close(res["gamma_min"], math.exp(-k_const / d_int), 1e-15, "并联 RL 闭式对拍")
    res_rc = rf_limits.bode_fano_limit("series_rc", 10.0, 5e-12,
                                       {"start": 1.0, "stop": 3.0, "unit": "GHz"})
    # K 大 10 倍 → 指数更大 → |Γ|_min 更小（界限更苛刻、匹配更差）
    ok(res["gamma_min"] < res_rc["gamma_min"],
       f"并联 RL 界限应比串联 RC 更差：{res['gamma_min']} < {res_rc['gamma_min']}")
    ok(0.0 < res["gamma_min"] < 1.0, "γ 应在 (0,1) 内")


def test_bode_fano_validation():
    raises(ValueError, lambda: rf_limits.bode_fano_limit("series_lc", 50.0, 2e-12,
                                                         {"start_hz": 1e9, "stop_hz": 2e9}),
           "非法负载形态")
    raises(ValueError, lambda: rf_limits.bode_fano_limit("parallel_rc", 0.0, 2e-12,
                                                         {"start_hz": 1e9, "stop_hz": 2e9}),
           "R 必须 > 0")
    raises(ValueError, lambda: rf_limits.bode_fano_limit("parallel_rc", 50.0, -2e-12,
                                                         {"start_hz": 1e9, "stop_hz": 2e9}),
           "C 必须 > 0")
    raises(ValueError, lambda: rf_limits.bode_fano_limit("parallel_rc", 50.0, 2e-12,
                                                         {"start_hz": 3e9, "stop_hz": 2e9}),
           "band 倒置应报错")
    raises(ValueError, lambda: rf_limits.bode_fano_limit("parallel_rc", 50.0, 2e-12, None),
           "band 缺失应报错")
    # ω² 类不带 f0 反解应报错；gamma_max 越界应报错
    raises(ValueError, lambda: rf_limits.max_fractional_bw("series_rc", 10.0, 5e-12, 0.3),
           "ω² 类缺 f0_hz 应报错")
    raises(ValueError, lambda: rf_limits.max_fractional_bw("parallel_rc", 50.0, 2e-12, 1.5),
           "gamma_max 必须 < 1")


def test_bode_fano_handlers_ok_and_error():
    good = rf_limits.bode_fano_limit_handler(
        {"load_kind": "parallel_rc", "r": 50.0, "c_or_l": 2e-12,
         "band": {"start_hz": 1.5e9, "stop_hz": 2.5e9}})
    eq(good.get("ok"), True, f"handler 应成功：{good}")
    close(good["gamma_min"], 0.0820849986238988, 1e-12, "handler 透传锚点值")
    bad = rf_limits.bode_fano_limit_handler({"load_kind": "parallel_rc"})
    ok("error" in bad, f"缺 band 应返回 error：{bad}")
    ok("band" in bad["error"], f"错误文案应点名 band：{bad['error']}")


# ---------------------------------------------------------------------------
# 三、max_fractional_bw 反解
# ---------------------------------------------------------------------------

def test_max_fractional_bw_roundtrip_plain():
    # 并联 RC 往返：先由 band 1.5–2.5 GHz 正解，再反解回 Δf_max ≈ 1 GHz（<1%）
    fwd = rf_limits.bode_fano_limit("parallel_rc", 50.0, 2e-12,
                                    {"start_hz": 1.5e9, "stop_hz": 2.5e9})
    inv = rf_limits.max_fractional_bw("parallel_rc", 50.0, 2e-12,
                                      fwd["gamma_min"], f0_hz=2e9)
    eq(inv["ok"], True, f"反解应成功：{inv}")
    rel = abs(inv["delta_f_max_hz"] - 1e9) / 1e9
    ok(rel < 0.01, f"plain 往返相对误差应 <1%：{rel}")
    close(inv["delta_f_max_hz"], 1e9, 1e-9, "plain 反解应精确还原 Δf")
    close(inv["fractional_bw"], 0.5, 1e-12, "分数带宽 Δf/f0 = 0.5")
    close(inv["band_max_hz"][0], 1.5e9, 1e-6, "反解带低端")
    close(inv["band_max_hz"][1], 2.5e9, 1e-6, "反解带高端")
    # 不带 f0 也应给出绝对带宽上限
    inv_no_f0 = rf_limits.max_fractional_bw("parallel_rc", 50.0, 2e-12, fwd["gamma_min"])
    close(inv_no_f0["delta_f_max_hz"], 1e9, 1e-9, "绝对带宽上限与 f0 无关")
    eq(inv_no_f0["fractional_bw"], None, "无 f0 时分数带宽为 None")


def test_max_fractional_bw_roundtrip_omega2():
    # ω² 类往返：串联 RC band 1–3 GHz（Δf = 2 GHz，中心 2 GHz）精确二次方程还原
    fwd = rf_limits.bode_fano_limit("series_rc", 10.0, 5e-12,
                                    {"start_hz": 1e9, "stop_hz": 3e9})
    inv = rf_limits.max_fractional_bw("series_rc", 10.0, 5e-12,
                                      fwd["gamma_min"], f0_hz=2e9)
    rel = abs(inv["delta_f_max_hz"] - 2e9) / 2e9
    ok(rel < 0.01, f"ω² 类往返相对误差应 <1%：{rel}")
    close(inv["delta_f_max_hz"], 2e9, 1e-9, "ω² 类二次方程精确还原 Δf")
    # 并联 RL 同带往返
    fwd_rl = rf_limits.bode_fano_limit("parallel_rl", 10.0, 5e-9,
                                       {"start_hz": 1e9, "stop_hz": 3e9})
    inv_rl = rf_limits.max_fractional_bw("parallel_rl", 10.0, 5e-9,
                                         fwd_rl["gamma_min"], f0_hz=2e9)
    close(inv_rl["delta_f_max_hz"], 2e9, 1e-9, "并联 RL 往返还原 Δf")


def test_max_fractional_bw_monotonic_gamma_and_handler():
    # |Γ|_max 越小（要求越苛刻）→ 允许带宽越窄（Δω_max = K/ln(1/γ)）
    loose = rf_limits.max_fractional_bw("parallel_rc", 50.0, 2e-12, 0.2)
    tight = rf_limits.max_fractional_bw("parallel_rc", 50.0, 2e-12, 0.05)
    ok(loose["delta_omega_max"] > tight["delta_omega_max"],
       f"更小 |Γ|_max 应对应更窄带宽：loose={loose['delta_omega_max']} tight={tight['delta_omega_max']}")
    # 手算核对：Δω_max = K/ln(1/0.2)，K = π/(2·50·2e-12) = π/2e-10
    k_const = math.pi / (2.0 * 50.0 * 2e-12)
    close(loose["delta_omega_max"], k_const / math.log(5.0), 1e-6, "Δω_max = K/ln(1/γ)")
    inv = rf_limits.max_fractional_bw_handler(
        {"load_kind": "parallel_rc", "r": 50.0, "c_or_l": 2e-12, "gamma_max": 0.2, "f0_hz": 2e9})
    eq(inv.get("ok"), True, f"handler 应成功：{inv}")
    bad = rf_limits.max_fractional_bw_handler({"load_kind": "parallel_rc"})
    ok("error" in bad, f"缺 gamma_max 应返回 error：{bad}")


# ---------------------------------------------------------------------------
# 四、best_order 最小性
# ---------------------------------------------------------------------------

def test_best_order_butterworth_minimality():
    # 最小性：n−1 不达标、n 达标。
    # 注：任务原文"20 dB @Ω=2 → n=3"不可能成立——n=3 恰为 18.129 dB < 20 dB，
    # 故改用真正给出 n=3 的锚点（18 dB），另补 20 dB → n=4 的一致性断言。
    close(rf_limits.filter_attenuation_db("butterworth", 2, 2.0), 12.30448921378274, 1e-9,
          "n=2 @Ω2 = 10log10(17)")
    close(rf_limits.filter_attenuation_db("butterworth", 3, 2.0), 18.129133566428553, 1e-9,
          "n=3 @Ω2 = 10log10(65)")
    n = rf_limits.best_order("butterworth", 18.0, 2.0)
    eq(n, 3, "butterworth 18 dB @Ω2 → n=3")
    ok(rf_limits.filter_attenuation_db("butterworth", n - 1, 2.0) < 18.0, "n−1=2 不达标")
    ok(rf_limits.filter_attenuation_db("butterworth", n, 2.0) >= 18.0, "n=3 达标")
    eq(rf_limits.best_order("butterworth", 20.0, 2.0), 4, "20 dB @Ω2 实为 n=4")
    # n=1 @Ω2 = 10log10(1+4) = 6.99 dB，3 dB 需求 1 阶即满足
    eq(rf_limits.best_order("butterworth", 3.0, 2.0), 1, "3 dB @Ω2 → n=1（6.99 dB ≥ 3）")
    eq(rf_limits.best_order("butterworth", 7.5, 2.0), 2, "7.5 dB @Ω2 → n=2")


def test_best_order_chebyshev_minimality():
    # 切比雪夫 0.1 dB 纹波 @Ω=2：n=2 → 3.307 dB、n=3 → 12.239 dB、n=4 → 23.427 dB
    # 10 dB 需求：n=2 不达标、n=3 达标 → 最小阶 3（任务意图：n−1 不过、n 过）
    eq(rf_limits.best_order("chebyshev", 10.0, 2.0, ripple_db=0.1), 3,
       "chebyshev 10 dB @Ω2 → n=3")
    ok(rf_limits.filter_attenuation_db("chebyshev", 2, 2.0) < 10.0, "n=2（3.307 dB）不达标")
    ok(rf_limits.filter_attenuation_db("chebyshev", 3, 2.0) >= 10.0, "n=3（12.239 dB）达标")
    # 20 dB @Ω2 需 n=4（n=3 只有 12.24 dB，任务原文 n=3 不可能成立，修正断言）
    eq(rf_limits.best_order("chebyshev", 20.0, 2.0, ripple_db=0.1), 4,
       "chebyshev 20 dB @Ω2 → n=4")
    eq(rf_limits.best_order("chebyshev", 0.05, 2.0, ripple_db=0.1), 1,
       "极小衰减 → n=1")


# ---------------------------------------------------------------------------
# 五、MAG / MSG 增益上限
# ---------------------------------------------------------------------------

_FET = {"gm": 56e-3, "gds": 1.2e-3, "cgs": 4.5e-12, "cgd": 1.5e-12,
        "cds": 0.0145e-12, "tau": 56.8e-12}
_FET_F = 2e9


def _fet_ir_copy():
    # 与 rf_limits._fet_ir 相同口径的 IR（独立写在测试里，供 linsolve 对拍）
    return {
        "schema": "ads-agent-circuit-linear",
        "schema_version": "0.1",
        "ports": [{"num": 1, "node": "P1"}, {"num": 2, "node": "P2"}],
        "elements": [{"id": "Q1", "kind": "FET3", "nodes": ["P1", "P2", "0"],
                      "params": dict(_FET)}],
    }


def test_max_available_gain_fet_hand_ratio():
    # 手算 |S21|/|S12|：共源本征模型 S21/S12 = y21/y12（同一分母 D 消掉），
    # y21 = gm·e^(−jωτ) − jωCgd，|y12| = ω·Cgd：
    #   ωτ = 2π·2e9·56.8e-12 = 0.71377 rad，ωCgd = 0.0188496 S
    #   |y21| = |0.056·cos(0.71377) − j(0.056·sin(0.71377) + 0.0188496)| = 0.0698…
    #   比值 = 3.7035410330528102 → MSG = 11.372 dB
    w = TWO_PI * _FET_F
    y21 = abs(_FET["gm"] * complex(math.cos(w * _FET["tau"]), -math.sin(w * _FET["tau"]))
              - 1j * w * _FET["cgd"])
    want_ratio = y21 / (w * _FET["cgd"])
    close(want_ratio, 3.7035410330528102, 1e-9, "手算比值锚点")

    res = rf_limits.max_available_gain(fet_params=dict(_FET), freqs_hz=[_FET_F])
    eq(res["ok"], True, f"应成功：{res['summary']}")
    eq(res["source"], "fet3", "来源应标 fet3")
    eq(len(res["points"]), 1, "单频点")
    pt = res["points"][0]
    eq(pt["freq_hz"], _FET_F, "频点")
    ok(pt["k"] is not None and math.isfinite(pt["k"]), f"K 应有限：{pt}")
    # 接口约定：K<1 → msg_db 有值、mag_db=None；K≥1 → mag_db 有值、msg_db=None
    if pt["k"] < 1.0:
        ok(pt["mag_db"] is None and pt["msg_db"] is not None,
           f"K<1 时 mag_db 必须为 None、msg_db 有值：{pt}")
        got_ratio = 10.0 ** (pt["msg_db"] / 20.0)
    else:
        ok(pt["msg_db"] is None and pt["mag_db"] is not None,
           f"K≥1 时 msg_db 必须为 None、mag_db 有值：{pt}")
        mag_lin = 10.0 ** (pt["mag_db"] / 20.0)
        k = pt["k"]
        got_ratio = mag_lin / (k - math.sqrt(max(k * k - 1.0, 0.0)))
    rel = abs(got_ratio - want_ratio) / want_ratio
    ok(rel < 0.01, f"|S21|/|S12| 手算与返回应一致（<1%）：got={got_ratio} want={want_ratio}")
    # K、|Δ| 与 linsolve.stability 一致
    stab = linsolve.stability(linsolve.solve(_fet_ir_copy(), [_FET_F])["S"])
    close(pt["k"], float(stab["K"][0].real), 1e-12, "K 与 linsolve.stability 一致")
    close(pt["delta_abs"], float(stab["delta_abs"][0].real), 1e-12, "|Δ| 与 linsolve.stability 一致")
    # summary
    sm = res["summary"]
    eq(sm["n_points"], 1, "summary 点数")
    eq(sm["n_failed"], 0, "无失败点")
    close(sm["k_min"], pt["k"], 1e-15, "k_min")


def test_max_available_gain_s2p_passive_anchor():
    # 合成无源衰减网络 s2p（RI 格式，列主序 S11 S21 S12 S22）：
    # s11=s22=0.099（−20.09 dB），s21=s12=0.316（−10 dB）→ |S21|/|S12| = 1
    # |Δ| = |0.099² − 0.316²| = 0.090055，|Δ|² = 0.008109903
    # K = (1 − 2·0.009801 + 0.008109903)/(2·0.316²) = 0.988507903/0.199712 = 4.94967…
    # K ≥ 1 → MAG = 1·(K − √(K²−1)) ≈ 0.102 ≈ −19.82 dB
    s11, s21, s12, s22 = 0.099, 0.316, 0.316, 0.099
    delta = abs(s11 * s22 - s12 * s21)
    k_hand = (1.0 - s11 ** 2 - s22 ** 2 + delta ** 2) / (2.0 * s12 * s21)
    mag_hand = (s21 / s12) * (k_hand - math.sqrt(k_hand * k_hand - 1.0))
    text = "# GHZ S RI R 50\n2.0 0.099 0.0 0.316 0.0 0.316 0.0 0.099 0.0\n"
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "atten.s2p")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        res = rf_limits.max_available_gain(s2p_file=path)
        # freqs_hz 插值路径（单点文件外推到两个频点，值应保持端值）
        res_i = rf_limits.max_available_gain(s2p_file=path, freqs_hz=[1e9, 3e9])
    eq(res["ok"], True, f"应成功：{res['summary']}")
    eq(res["source"], "s2p", "来源应标 s2p")
    pt = res["points"][0]
    close(pt["k"], k_hand, 1e-9, "K 手算对拍")
    ok(pt["k"] >= 1.0, "无源互易网络应 K ≥ 1")
    eq(pt["msg_db"], None, "K≥1 时 msg_db 应为 None")
    mag_db = 20.0 * math.log10(mag_hand)
    close(pt["mag_db"], mag_db, 1e-9, f"MAG 手算对拍（{mag_db:.4f} dB）")
    eq(pt["gain_kind"], "MAG", "增益类别")
    eq(len(res_i["points"]), 2, "插值路径应给出 2 点")
    close(res_i["points"][0]["mag_db"], pt["mag_db"], 1e-9, "外推端值一致")


def test_max_available_gain_s2p_zero_s12():
    # |S12| = 0（理想隔离）→ 该频点 k/msg_db/mag_db 全 None，reasons 记录原因
    text = "# GHZ S RI R 50\n2.0 0.2 0.0 0.8 0.0 0.0 0.0 0.3 0.0\n"
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "isolator.s2p")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        res = rf_limits.max_available_gain(s2p_file=path)
    eq(res["ok"], True, f"整体仍应 ok：{res['summary']}")
    pt = res["points"][0]
    ok(pt["k"] is None and pt["msg_db"] is None and pt["mag_db"] is None,
       f"|S12|=0 频点三项应全为 None：{pt}")
    ok("S12" in pt.get("reason", ""), f"reason 应点名 S12：{pt.get('reason')}")
    sm = res["summary"]
    eq(sm["n_failed"], 1, "summary 应记 1 个失败点")
    eq(len(sm["reasons"]), 1, "reasons 列表")
    ok("S12" in sm["reasons"][0]["reason"], "summary reasons 应含原因文案")


def test_max_available_gain_multi_freq_summary():
    res = rf_limits.max_available_gain(fet_params=dict(_FET),
                                       freqs_hz=[1e9, 2e9, 4e9])
    eq(len(res["points"]), 3, "3 个频点")
    sm = res["summary"]
    eq(sm["n_points"], 3, "summary 点数")
    ks = [p["k"] for p in res["points"]]
    ok(all(k is not None for k in ks), f"常规 FET 三点 K 都应有限：{ks}")
    close(sm["k_min"], min(ks), 1e-15, "k_min")
    close(sm["k_max"], max(ks), 1e-15, "k_max")
    ok(sm["best_gain_db"] is not None and sm["best_gain_kind"] in ("MAG", "MSG"),
       f"best_gain 应有类别：{sm}")
    gains = [p["gain_db"] for p in res["points"]]
    close(sm["best_gain_db"], max(gains), 1e-12, "best_gain 应为逐点最大")
    ok(sm["n_failed"] == 0 and sm["reasons"] == [], "正常 FET 无失败点")


def test_max_available_gain_validation_and_handler():
    raises(ValueError, lambda: rf_limits.max_available_gain(), "二者皆缺应报错")
    raises(ValueError, lambda: rf_limits.max_available_gain(
        s2p_file="x.s2p", fet_params=dict(_FET)), "二者同时给应报错")
    raises(ValueError, lambda: rf_limits.max_available_gain(fet_params=dict(_FET)),
           "fet 路径缺 freqs_hz 应报错")
    raises(ValueError, lambda: rf_limits.max_available_gain(
        fet_params={"gm": 0.0}, freqs_hz=[2e9]), "gm 必须 > 0")
    raises(ValueError, lambda: rf_limits.max_available_gain(
        fet_params={**_FET, "cgd": -1e-12}, freqs_hz=[2e9]), "负电容应报错")
    bad = rf_limits.max_available_gain_handler({})
    ok("error" in bad, f"空参数 handler 应返回 error：{bad}")
    good = rf_limits.max_available_gain_handler(
        {"fet_params": dict(_FET), "freqs_hz": [_FET_F]})
    eq(good.get("ok"), True, f"handler 应成功：{good.get('summary')}")


if __name__ == "__main__":
    raise SystemExit(run(globals()))
