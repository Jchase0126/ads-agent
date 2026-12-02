# -*- coding: utf-8 -*-
"""GP 代理模型 —— 优化回路第一波（契约 1.4，Agent C；仅被 compute worker import）。

纯 numpy 实现：只 import 标准库 + numpy，**禁止 sklearn/scipy/pandas**
（依赖红线；tests/test_gp_surrogate.py 里有 import 拦截断言）。

实现要点（对应 docs/specs/优化回路接口契约.md 1.4 节与任务书）：

* RBF 核、ARD：各维独立长度尺度，初始值 = 各维中位数成对距离（退化回退 1.0）；
  再在 [0.3×, 1×, 3×] 均匀乘子网格上按**对数边际似然**做一维尺度搜索
  （纯手写，无优化库）。
* 噪声方差下限 sigma2 = max(var(y)×1e-2, 1e-9)；信号方差 amp2 = max(var(y), 1e-12)。
* Cholesky 分解 + 对角抖动（1e-9×核均值尺度起步，×10 逐档加码 6 次）防奇异；
  仍失败 → model["degraded"]=True，predict 对相应点返回 std=inf，不抛异常
  （策略层据此回退）。
* 目标方向统一为**最小化**：y_best = 当前最优（最小）观测值；maximize 目标
  由调用方先取负再进来（编排器纪律，契约 1.3）。
  acq 分数统一"越大越好"：EI 为期望改进本身；UCB 为乐观均值 κ·σ−μ（κ=2.0）。
* log 维已由调用方变换为 log10 值，本模块只在给定 bounds 内均匀采样；
  fit 的 log_dims 仅作元数据记录。
* 距离一律为各维跨度归一的欧氏距离（span=0 的维按 1 计）。候选最小间距过滤
  （对已选点与训练点）= 归一距离 ≥ 1%；forbidden 邻域半径 = 归一距离 5%，
  硬剔除（候选不足 k 个时宁可少选，不放松间距/避让约束）。
* bounds 外的候选（仅当编排器经 candidates= 传入扩展候选，例如 sweep 粗点时
  可能出现）照常评分但硬标 out_of_envelope=True；bounds 内均匀采样时恒 False。
* 退化输入（n=0/1、y 全常数、重复点、NaN/Inf、Cholesky 失败、payload 缺键）
  一律不抛未捕获异常：返回 degraded=True 的模型 / std=inf 的预测 /
  空 points + error 字段。

对数边际似然：log p(y) = −½·ycᵀK̃⁻¹yc − ½·logdet(K̃) − n/2·log(2π)，
其中 K̃ = K + σ²I（+抖动），yc = y − mean(y)。
"""

from __future__ import annotations

import math

import numpy as np

__all__ = ["fit", "predict", "acquisition", "next_batch"]

_KAPPA_UCB = 2.0          # UCB 系数（任务书固定值）
_MIN_DIST_FRAC = 0.01     # 候选最小间距（各维跨度归一）
_FORBIDDEN_RADIUS = 0.05  # forbidden 邻域半径（各维跨度归一）
_JITTER_BASE = 1e-9       # 初始对角抖动 = 1e-9 × 核均值尺度
_JITTER_TRIES = 6         # 抖动 ×10 加码次数上限
_SCALE_GRID = (0.3, 1.0, 3.0)  # 长度尺度一维搜索网格（× 初始值）
_STD_TINY = 1e-300        # σ 视为零的下限（EI 数值保护）
_CHUNK = 4096             # 距离矩阵分块行数（控内存）


# ---------------------------------------------------------------------------
# 内部小工具
# ---------------------------------------------------------------------------

def _empty_result(error=None):
    """acquisition/next_batch 的空结果（不抛异常路径的统一形状）。"""
    out = {"points": [], "acq": [], "out_of_envelope": []}
    if error:
        out["error"] = str(error)
    return out


def _new_model():
    return {
        "X": None, "y": None, "alpha": None, "L": None,
        "lengthscales": [], "sigma2": 1.0, "n": 0, "amp2": 1.0,
        "y_mean": 0.0, "degraded": False, "error": None, "dim": 0,
        "log_dims": [], "scale_mult": 1.0, "log_ml": None, "jitter": None,
    }


def _mark_degraded(model, reason):
    model["degraded"] = True
    model["error"] = reason
    return model


def _to_matrix(X):
    """list[list[float]] / 1-D 列表 / ndarray → (n, d) float 矩阵。

    1-D 输入解释为 n 个一维样本（reshape(-1,1)）——契约口径是 list[list]，
    一维情形允许 list[float] 简写。
    """
    arr = np.asarray(X, dtype=float)
    if arr.ndim == 0:
        arr = arr.reshape(1, 1)
    elif arr.ndim == 1:
        arr = arr.reshape(-1, 1)
    elif arr.ndim != 2:
        raise ValueError(f"X 维度异常: shape={arr.shape}")
    return arr


def _sqdist(A, B, ell):
    """跨度无关的加权平方距离矩阵 (len(A), len(B))：Σ_d ((a_d-b_d)/ℓ_d)²。"""
    sq = np.zeros((A.shape[0], B.shape[0]), dtype=float)
    for j in range(ell.shape[0]):
        dz = (A[:, j][:, None] - B[:, j][None, :]) / ell[j]
        sq += dz * dz
    return sq


def _kernel(A, B, ell, amp2):
    """RBF 核矩阵 amp2·exp(-½·sqdist)。"""
    return amp2 * np.exp(-0.5 * _sqdist(A, B, ell))


def _chol(K):
    """带抖动加码的 Cholesky。成功 → (L, jitter)；失败 → (None, None)。"""
    n = K.shape[0]
    if n == 0:
        return np.zeros((0, 0)), 0.0
    diag_mean = float(np.mean(np.diag(K)))
    if not math.isfinite(diag_mean) or diag_mean <= 0.0:
        diag_mean = 1.0
    jitter = _JITTER_BASE * diag_mean + 1e-300
    eye = np.eye(n)
    for _ in range(_JITTER_TRIES):
        try:
            L = np.linalg.cholesky(K + jitter * eye)
        except np.linalg.LinAlgError:
            jitter *= 10.0
            continue
        # 含 NaN/Inf 的矩阵并非处处抛错：numpy 2.x 的 Windows 轮子（新版
        # LAPACK）会不报错地返回含 NaN 的因子（2026-12-02 CI 实测；1.26 会抛）。
        # 这种"成功"同样是失败，不能放行给 solve。
        if bool(np.all(np.isfinite(L))):
            return L, float(jitter)
        jitter *= 10.0
    return None, None


def _chol_solve(L, b):
    """解 (L·Lᵀ)·x = b，即 K̃·x = b（K̃ 为加噪+抖动后的核矩阵）。"""
    tmp = np.linalg.solve(L, b)
    return np.linalg.solve(L.T, tmp)


def _log_ml(L, yc):
    """给定 Cholesky 因子 L 的对数边际似然（Rasmussen & Williams 5.1）。"""
    try:
        a = _chol_solve(L, yc)
    except np.linalg.LinAlgError:
        return float("-inf")
    if not np.all(np.isfinite(a)):
        return float("-inf")
    # slogdet(L) 给的是 log|L| = ½·log|K̃|；完整的 logdet(K̃) = 2·log|L|
    # sign 为 NaN 时 `sign <= 0` 不成立，必须写成 `not (sign > 0)` 才拦得住。
    sign, logdet_L = np.linalg.slogdet(L)
    if not (sign > 0) or not math.isfinite(float(logdet_L)):
        return float("-inf")
    logdet_k = 2.0 * float(logdet_L)
    n = float(yc.shape[0])
    return float(-0.5 * float(yc @ a) - 0.5 * logdet_k - 0.5 * n * math.log(2.0 * math.pi))


def _median_lengthscales(Xm):
    """各维初始长度尺度 = 该维成对距离的中位数（n<2 或中位数非正 → 1.0）。"""
    n, d = Xm.shape
    ell = np.empty(d, dtype=float)
    for j in range(d):
        med = 0.0
        if n >= 2:
            col = Xm[:, j]
            diffs = np.abs(col[:, None] - col[None, :])
            iu = np.triu_indices(n, k=1)
            if iu[0].size:
                med = float(np.median(diffs[iu]))
        if not math.isfinite(med) or med <= 0.0:
            med = 1.0
        ell[j] = med
    return ell


def _norm_pdf(z):
    return math.exp(-0.5 * z * z) / math.sqrt(2.0 * math.pi)


def _norm_cdf(z):
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _min_dist_to(P, ref, span_eff):
    """P 中每行到 ref 全部行的最小归一欧氏距离（分块算，控内存）。

    ref 为空 → 全 inf（无约束）。ref 中非有限行剔除。
    """
    m = int(P.shape[0])
    if ref is None or ref.size == 0:
        return np.full(m, np.inf)
    ref = ref[np.all(np.isfinite(ref), axis=1)]
    if ref.shape[0] == 0:
        return np.full(m, np.inf)
    out = np.empty(m, dtype=float)
    for s in range(0, m, _CHUNK):
        chunk = P[s:s + _CHUNK]
        sq = _sqdist(chunk, ref, span_eff)  # 归一距离 = sqrt(Σ((a-b)/span)²)
        out[s:s + chunk.shape[0]] = np.sqrt(np.maximum(sq.min(axis=1), 0.0))
    return out


# ---------------------------------------------------------------------------
# 契约 1.4 公开 API
# ---------------------------------------------------------------------------

def fit(X, y, *, log_dims=[]):
    """拟合 GP（契约 1.4 签名）。返回 dict：X/y/alpha/L/lengthscales/sigma2/n
    （外加 amp2/y_mean/degraded/error/dim/log_dims/scale_mult/log_ml/jitter）。

    退化输入不抛异常：返回 degraded=True 的模型。
    """
    model = _new_model()
    try:
        model["log_dims"] = [int(v) for v in (log_dims or [])]
    except (TypeError, ValueError):
        model["log_dims"] = []

    try:
        Xm = _to_matrix(X)
        yv = np.asarray(y, dtype=float).reshape(-1)
    except (TypeError, ValueError) as exc:
        return _mark_degraded(model, f"fit: X/y 无法转换为数值数组: {exc}")

    n = int(Xm.shape[0])
    if n != int(yv.shape[0]):
        return _mark_degraded(model, f"fit: X 行数 {n} != y 长度 {int(yv.shape[0])}")

    model["X"] = Xm
    model["y"] = yv
    model["n"] = n
    model["dim"] = int(Xm.shape[1])

    if n == 0:
        # 空数据：无拟合可言。predict 走先验（mean=0, std=1），
        # acquisition 退化为随机探索（先验处处同分）。
        model["degraded"] = True
        model["error"] = "fit: 空数据，未拟合（predict 走先验回退）"
        return model

    if not np.all(np.isfinite(yv)):
        return _mark_degraded(model, "fit: y 含非有限值（NaN/Inf），拒绝拟合")
    # X 的 NaN/Inf 必须在这里显式拦截。原先指望"核矩阵含 NaN → Cholesky 抛错
    # → 自然落入 degraded"，但 numpy 2.x 的 LAPACK 对含 NaN 的矩阵不抛错，
    # 会返回含 NaN 的因子并一路算出 NaN 的 alpha（2026-12-02 CI 实测）。
    if not np.all(np.isfinite(Xm)):
        return _mark_degraded(model, "fit: X 含非有限值（NaN/Inf），拒绝拟合")

    var_y = float(np.var(yv))
    amp2 = max(var_y, 1e-12)                 # 信号方差（y 全常数时几乎为 0 → 后验均值常数）
    sigma2 = max(var_y * 1e-2, 1e-9)         # 噪声方差下限（契约：max(var(y)×1e-2, 1e-9)）
    y_mean = float(np.mean(yv))
    yc = yv - y_mean
    ell0 = _median_lengthscales(Xm)

    # 一维尺度搜索：[0.3×, 1×, 3×] × 初始中位距离，按对数边际似然取最优。
    best = None  # (log_ml, ell, mult, L, jitter)
    grid = _SCALE_GRID if n >= 2 else (1.0,)
    for mult in grid:
        ell = ell0 * mult
        K = _kernel(Xm, Xm, ell, amp2) + sigma2 * np.eye(n)
        L, jit = _chol(K)
        if L is None:
            continue
        ml = _log_ml(L, yc)
        if best is None or ml > best[0]:
            best = (ml, ell, float(mult), L, jit)

    if best is None:
        return _mark_degraded(model, "fit: Cholesky 失败（含抖动加码仍奇异）")

    ml, ell, mult, L, jit = best
    try:
        alpha = _chol_solve(L, yc)
    except np.linalg.LinAlgError:
        return _mark_degraded(model, "fit: alpha 求解失败")
    # solve 对病态/含非有限值的三角阵同样可能不抛错而给出 NaN（见 _chol 注释）。
    if not np.all(np.isfinite(alpha)):
        return _mark_degraded(model, "fit: alpha 含非有限值（数值不稳），拒绝拟合")

    model.update({
        "alpha": alpha,
        "L": L,
        "lengthscales": [float(v) for v in ell],
        "sigma2": float(sigma2),
        "amp2": float(amp2),
        "y_mean": float(y_mean),
        "degraded": False,
        "error": None,
        "scale_mult": mult,
        "log_ml": float(ml),
        "jitter": float(jit) if jit is not None else None,
    })
    return model


def predict(model, Xq):
    """逐点后验 mean/std（契约 1.4 签名）→ (list[float], list[float])。

    数值不稳（Cholesky/求解失败、非有限中间量、维度不匹配）→ 对应点 std=inf，
    并把 model["degraded"] 置 True；不抛异常。空模型（n=0）走先验：
    mean=y_mean（默认 0）、std=sqrt(amp2)（默认 1）。
    """
    if not isinstance(model, dict):
        model = {}
    n = int(model.get("n") or 0)
    amp2 = float(model.get("amp2") or 0.0)
    y_mean = float(model.get("y_mean") or 0.0)
    if not math.isfinite(amp2) or amp2 < 0.0:
        amp2 = 1.0
    if not math.isfinite(y_mean):
        y_mean = 0.0

    try:
        Q = _to_matrix(Xq)
    except (TypeError, ValueError):
        return [], []
    nq = int(Q.shape[0])
    if nq == 0:
        return [], []

    if n == 0:
        std0 = math.sqrt(amp2)
        return [y_mean] * nq, [std0] * nq

    Xm = model.get("X")
    alpha = model.get("alpha")
    L = model.get("L")
    ell = np.asarray(model.get("lengthscales") or [], dtype=float)
    d = int(model.get("dim") or 0)

    inf = float("inf")
    if (Xm is None or alpha is None or L is None or model.get("degraded")
            or ell.shape[0] != d or d == 0 or Q.shape[1] != d):
        model["degraded"] = True
        if model.get("error") is None:
            model["error"] = "predict: 模型不可用（degraded/维度不匹配）"
        return [y_mean] * nq, [inf] * nq

    try:
        Ks = _kernel(Q, Xm, ell, amp2)          # (nq, n)
        mean = y_mean + Ks @ alpha              # (nq,)
        V = np.linalg.solve(L, Ks.T)            # (n, nq) = L⁻¹·k*ᵀ
        var = amp2 - np.sum(V * V, axis=0)      # (nq,) 方差 = k(x,x) − ‖L⁻¹k*‖²
    except (np.linalg.LinAlgError, ValueError):
        # 批量失败 → 逐点重算，仍失败的单点标 inf。
        mean = np.empty(nq, dtype=float)
        var = np.empty(nq, dtype=float)
        for i in range(nq):
            try:
                ks = _kernel(Q[i:i + 1], Xm, ell, amp2).reshape(-1)
                v = np.linalg.solve(L, ks)
                mean[i] = y_mean + float(ks @ alpha)
                var[i] = amp2 - float(v @ v)
            except (np.linalg.LinAlgError, ValueError):
                mean[i] = y_mean
                var[i] = -1.0  # 标记失败
                model["degraded"] = True

    bad = (~np.isfinite(mean)) | (~np.isfinite(var)) | (var < -0.0)
    if np.any(bad):
        model["degraded"] = True
    var = np.where(bad, -1.0, var)
    var = np.maximum(var, 0.0)
    std = np.sqrt(var)
    std = np.where(bad, inf, std)
    mean = np.where(np.isfinite(mean), mean, y_mean)
    return [float(v) for v in mean], [float(v) for v in std]


def acquisition(model, bounds, k, *, acq="ei", y_best=None,
                n_candidates=2000, rng_seed=0, forbidden=[], candidates=None):
    """随机候选 + 采集函数选 top-k（契约 1.4 签名 + 可选 candidates 扩展池）。

    candidates：编排器传入的扩展候选（例如 sweep 粗点），与随机候选合并评分；
    bounds 外的扩展候选硬标 out_of_envelope=True（bounds 内采样恒 False）。
    返回 {"points": [[...]], "acq": [...], "out_of_envelope": [bool...]}；
    失败/空池 → 三键空表（可附 error），不抛异常。
    候选不足 k 个（间距/避让过滤后）宁可少选，不放松约束。
    """
    def _empty(err=None):
        return _empty_result(err)

    try:
        k = int(k)
    except (TypeError, ValueError):
        return _empty("acquisition: k 必须是整数")
    if k < 1:
        return _empty("acquisition: k 必须 ≥ 1")

    try:
        B = np.asarray(bounds, dtype=float)
    except (TypeError, ValueError) as exc:
        return _empty(f"acquisition: bounds 转换失败: {exc}")
    if B.ndim != 2 or B.shape[1] != 2 or B.shape[0] == 0:
        return _empty("acquisition: bounds 需为非空 [(lo, hi), ...] 表")

    low = B[:, 0].astype(float).copy()
    high = B[:, 1].astype(float).copy()
    swapped = high < low
    if np.any(swapped):
        low[swapped], high[swapped] = high[swapped], low[swapped].copy()
    d = int(B.shape[0])
    span = high - low
    span_eff = np.where(span > 0.0, span, 1.0)   # span=0 的维按 1 计（归一距离用）

    # --- 候选池：bounds 内均匀采样（RandomState(rng_seed)）+ 可选扩展候选 ---
    try:
        nc = max(int(n_candidates or 0), 0)
    except (TypeError, ValueError):
        nc = 0
    pools, flags = [], []
    if nc > 0:
        rs = np.random.RandomState(int(rng_seed))
        u = rs.uniform(size=(nc, d))
        pools.append(low[None, :] + u * span[None, :])
        flags.append(np.zeros(nc, dtype=bool))
    if candidates is not None:
        try:
            C = _to_matrix(candidates)
        except (TypeError, ValueError) as exc:
            return _empty(f"acquisition: candidates 转换失败: {exc}")
        if C.size:
            if C.shape[1] != d:
                return _empty(
                    f"acquisition: candidates 维度 {int(C.shape[1])} != bounds 维度 {d}")
            oob = np.any((C < low) | (C > high), axis=1)
            pools.append(C)
            flags.append(oob)
    if not pools:
        return _empty("acquisition: 候选池为空（n_candidates=0 且未传 candidates）")
    P = np.vstack([p for p in pools if p.size])
    oob_flag = np.concatenate([f for f in flags if f.size]) if flags else np.zeros(P.shape[0], bool)
    m = int(P.shape[0])

    # --- 采集函数评分（统一"越大越好"）---
    mean_l, std_l = predict(model, P.tolist())
    mean = np.asarray(mean_l, dtype=float)
    std = np.asarray(std_l, dtype=float)
    aq = (acq or "ei").strip().lower()
    if aq == "ei":
        if y_best is None:
            ymod = np.asarray(model.get("y") if isinstance(model, dict) else None,
                              dtype=float) if isinstance(model, dict) else np.empty(0)
            ymod = ymod[np.isfinite(ymod)] if ymod.size else ymod
            yb = float(np.min(ymod)) if ymod.size else 0.0
        else:
            try:
                yb = float(y_best)
            except (TypeError, ValueError):
                yb = 0.0
        std_safe = np.where(std > _STD_TINY, std, 1.0)   # σ≈0 时走解析退化分支，z 只是占位
        z = (yb - mean) / std_safe
        cdf = np.array([_norm_cdf(v) for v in z], dtype=float)
        pdf = np.exp(-0.5 * z * z) / math.sqrt(2.0 * math.pi)
        score = np.where(std > _STD_TINY,
                         (yb - mean) * cdf + std * pdf,
                         np.maximum(yb - mean, 0.0))
    elif aq == "ucb":
        score = _KAPPA_UCB * std - mean   # 最小化的乐观均值（κ=2.0）
    else:
        return _empty(f"acquisition: 未知 acq={acq!r}（支持 ei / ucb）")
    score = np.where(np.isnan(score), -np.inf, score)   # NaN 永不入选；inf 保留（退化模型等价随机）

    # --- 硬约束：forbidden 邻域剔除；间距过滤（已选点 + 训练点，归一距离 1%）---
    forb = None
    if forbidden:
        try:
            F = _to_matrix(forbidden)
        except (TypeError, ValueError):
            F = np.empty((0, 0))
        if F.size and F.shape[1] == d:
            forb = F
    dmin_forb = _min_dist_to(P, forb, span_eff)
    in_forbidden = dmin_forb <= _FORBIDDEN_RADIUS

    Xm = model.get("X") if isinstance(model, dict) else None
    dmin_train = _min_dist_to(P, Xm if (Xm is not None and getattr(Xm, "size", 0)) else None,
                              span_eff)

    order = np.argsort(-score, kind="stable")
    sel = []
    for i in order:
        if len(sel) >= k:
            break
        i = int(i)
        if in_forbidden[i]:
            continue
        if dmin_train[i] < _MIN_DIST_FRAC:
            continue
        if sel:
            dif = (P[sel] - P[i]) / span_eff[None, :]
            if float(np.sqrt(np.min(np.sum(dif * dif, axis=1)))) < _MIN_DIST_FRAC:
                continue
        sel.append(i)

    return {
        "points": [[float(v) for v in P[i]] for i in sel],
        "acq": [float(score[i]) for i in sel],
        "out_of_envelope": [bool(oob_flag[i]) for i in sel],
    }


def next_batch(payload):
    """worker 入口（契约 1.4 签名）：fit → acquisition。

    payload 键：X / y / bounds / k / acq / y_best / rng_seed / forbidden /
    log_dims（可选 n_candidates / candidates）。返回同 acquisition +
    model_diag = {"n", "lengthscales", "degraded"}。
    任何意外（缺键/类型错/数值崩）→ 空 points + error 字段，不抛异常。
    """
    if not isinstance(payload, dict):
        return _empty_result("next_batch: payload 必须是 dict")
    try:
        X = payload.get("X")
        y = payload.get("y")
        bounds = payload.get("bounds")
        k = payload.get("k")
        acq = payload.get("acq")
        y_best = payload.get("y_best")
        rng_seed = payload.get("rng_seed")
        forbidden = payload.get("forbidden")
        log_dims = payload.get("log_dims")
        n_candidates = payload.get("n_candidates")
        candidates = payload.get("candidates")

        model = fit(X if X is not None else [], y if y is not None else [],
                    log_dims=log_dims if log_dims is not None else [])
        result = acquisition(
            model,
            bounds if bounds is not None else [],
            k if k is not None else 0,
            acq=acq if acq is not None else "ei",
            y_best=y_best,
            n_candidates=n_candidates if n_candidates is not None else 2000,
            rng_seed=rng_seed if rng_seed is not None else 0,
            forbidden=forbidden if forbidden is not None else [],
            candidates=candidates,
        )
        out = dict(result)
        out["model_diag"] = {
            "n": int(model.get("n") or 0),
            "lengthscales": [float(v) for v in (model.get("lengthscales") or [])],
            "degraded": bool(model.get("degraded")),
        }
        return out
    except Exception as exc:  # noqa: BLE001 —— worker 里绝不允许未捕获异常
        out = _empty_result(f"next_batch failed: {exc!r}")
        out["model_diag"] = {"n": 0, "lengthscales": [], "degraded": True}
        return out
