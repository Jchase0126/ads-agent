# -*- coding: utf-8 -*-
"""拓扑库行为卡的数值验证：每条"理论认知"都交给求解器算一遍。

不需要 ADS、纯离线、依赖 numpy。拓扑条目里声明的行为卡（behavior.checks）是
给人读的理论，也是给 Agent 用的知识 —— 这里用快评求解器逐条核对，写错的条目
（比如把带通写成了陷波、渐近斜率差一个阶次）会直接报出来。

做法：条目用默认值实例化成 IR，按元件值粗估特征频率 fc，在 fc/1e4 ~ fc/1e4×1e8
（8 个十倍程）的对数网格上求解，然后：

* dc_path / hf_path：看两端极限下 |S21| 是接近 1（through）、接近 0 且输入呈开路
  （blocked，S11 接近 +1）还是接近 0 且输入被对地短路（shunt_short，S11 接近 −1）；
* notch_at：|S21| 在表达式给出的频率附近出现深于 30 dB 的极小值，且位置偏差在容差内；
* slope：远离特征频率那一侧的渐近斜率与声明一致（容差 2 dB/dec + 10%）；
* phase_trend：带内 S21 解卷绕相位增量与声明走势（lag/lead/flat）一致；
* s21_min_db / s21_max_db / s11_max_db：声明频段内 |S21| 或 |S11|（dB）的最小/最大值
  不越界；
* gd_flatness_ns：声明频段内 S21 群时延（np.gradient 对解卷绕相位）峰峰值不越界；
* k_min：全频段 Rollett 稳定系数 K 的最小值不低于声明下限。

另外：无源条目必须互易（S12 = S21）且不放大（|Sij| ≤ 1）；含晶体管的条目只要求
求解成功、结果有限。

运行::

    python -m unittest tests.test_topology_behavior -v
"""

import math
import os
import sys
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(HERE)
for _p in (ROOT, os.path.join(ROOT, "backend")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import numpy as np  # noqa: E402

import circuit_ir  # noqa: E402
import linsolve  # noqa: E402
import topology_lib  # noqa: E402

TWO_PI = 2.0 * math.pi
#: 通带判据：|S21| 高于此值算直通（约 −1 dB）
_THROUGH = 0.89
#: 阻带判据：|S21| 低于此值算阻断（约 −30 dB）
_BLOCKED = 0.03
#: 陷波最小深度（dB）
_NOTCH_DEPTH_DB = -30.0
_PREFIX = {"f": 1e-15, "p": 1e-12, "n": 1e-9, "u": 1e-6, "m": 1e-3,
           "k": 1e3, "M": 1e6, "G": 1e9, "T": 1e12}


def _defaults(entry):
    return {name: spec["default"] for name, spec in (entry.get("variables") or {}).items()
            if spec.get("default") is not None}


def _si_values(entry):
    """变量名 → SI 值（默认值）。"""
    out = {}
    for name, spec in (entry.get("variables") or {}).items():
        if spec.get("default") is None:
            continue
        unit = str(spec.get("unit") or "")
        factor = _PREFIX.get(unit[:1]) if len(unit) > 1 else None
        out[name] = float(spec["default"]) * (factor if factor is not None else 1.0)
    return out


def _corner_frequencies(circuit):
    """由元件值粗估电路的各个拐角频率（Hz）；理想导线不参与。"""
    corners = []
    elements = []
    for el in circuit["elements"]:
        if el["kind"] == "R" and el["params"]["R"] <= 0.01:
            continue                                   # 直通导线
        elements.append(el)
    for a in elements:
        pa = a["params"]
        for b in elements:
            pb = b["params"]
            if a is b:
                continue
            if a["kind"] == "L" and b["kind"] == "C":
                corners.append(1.0 / (TWO_PI * math.sqrt(pa["L"] * pb["C"])))
            if a["kind"] == "R" and b["kind"] == "C":
                corners.append(1.0 / (TWO_PI * pa["R"] * pb["C"]))
            if a["kind"] == "R" and b["kind"] == "L":
                corners.append(pa["R"] / (TWO_PI * pb["L"]))
        if a["kind"] == "TLIN":
            corners.append(pa["F"] * 360.0 / max(abs(pa["E"]), 1e-9))
        if a["kind"] == "L" and pa.get("R"):
            corners.append(pa["R"] / (TWO_PI * pa["L"]))
        if a["kind"] == "C" and pa.get("R"):
            corners.append(1.0 / (TWO_PI * pa["R"] * pa["C"]))
        if a["kind"] == "FET3":
            corners.append(pa["gm"] / (TWO_PI * max(pa["cgs"] + pa["cgd"], 1e-30)))
        if a["kind"] == "BJT3":
            corners.append(1.0 / (TWO_PI * pa["rpi"] * max(pa["cpi"] + pa["cmu"], 1e-30)))
    corners = [f for f in corners if math.isfinite(f) and f > 0]
    if not corners:
        return 1e9
    return float(math.exp(np.log(np.asarray(corners)).mean()))


def _classify(s21, s11):
    a21 = abs(s21)
    if a21 > _THROUGH:
        return "through"
    if a21 < _BLOCKED:
        if abs(s11) > 0.9 and s11.real < 0:
            return "shunt_short"
        return "blocked"
    return "partial"


def _slope(freqs, db, side):
    decade = np.log10(freqs)
    if side == "low":
        i0 = 0
        i1 = int(np.argmin(np.abs(decade - (decade[0] + 1.0))))
    else:
        i1 = len(freqs) - 1
        i0 = int(np.argmin(np.abs(decade - (decade[-1] - 1.0))))
    return float((db[i1] - db[i0]) / (decade[i1] - decade[i0]))


def _phase_band(fc, region):
    """按特征频率 fc 与区域名生成 phase_summary 用的频段字典。"""
    if region == "full":
        return None
    if region == "low":
        return {"start_hz": fc * 1e-4, "stop_hz": fc * 1e-1}
    if region == "high":
        return {"start_hz": fc * 100.0, "stop_hz": fc * 1e4}
    return {"start_hz": fc * 0.1, "stop_hz": fc * 10.0}


def _verify(entry, circuit, freqs, S, fc=None):
    """逐条核对行为卡，返回失败说明列表。"""
    names = _si_values(entry)
    failures, checked = [], 0
    s21, s11 = S[:, 1, 0], S[:, 0, 0]
    s12, s22 = S[:, 0, 1], S[:, 1, 1]
    db = 20.0 * np.log10(np.maximum(np.abs(s21), 1e-300))
    db11 = 20.0 * np.log10(np.maximum(np.abs(s11), 1e-300))
    for check in topology_lib.behavior_checks(entry):
        if check.get("kind") != "check":
            continue
        kind = check.get("type")
        checked += 1
        if kind in ("dc_path", "hf_path"):
            expected = check.get("value")
            index = 0 if kind == "dc_path" else len(freqs) - 1
            actual = _classify(s21[index], s11[index])
            if actual != expected:
                failures.append("%s：声明 %s，实得 %s（|S21|=%.1f dB，S11=%s）" % (
                    kind, expected, actual, db[index], np.round(s11[index], 3)))
        elif kind == "notch_at":
            target = topology_lib.evaluate_expression(check["expr"], names)
            window = np.abs(freqs - target) <= target * 0.5
            if not window.any():
                failures.append("notch_at：目标频率 %.6g Hz 不在求解频带内" % target)
                continue
            index = int(np.argmin(np.where(window, db, np.inf)))
            local = (0 < index < len(freqs) - 1
                     and db[index] <= db[index - 1] and db[index] <= db[index + 1])
            rel = abs(freqs[index] - target) / target
            if not local or rel > float(check.get("tol_rel", 0.02)) or db[index] > _NOTCH_DEPTH_DB:
                failures.append("notch_at：声明 %.6g Hz，实得极小值 %.6g Hz（相对偏差 %.2e，"
                                "深度 %.1f dB，局部极小=%s）" % (
                                    target, freqs[index], rel, db[index], local))
        elif kind == "slope":
            expected = float(check.get("db_per_dec", 0))
            actual = _slope(freqs, db, check.get("side"))
            if abs(actual - expected) > 2.0 + 0.1 * abs(expected):
                failures.append("slope(%s)：声明 %+.0f dB/dec，实得 %+.1f dB/dec" % (
                    check.get("side"), expected, actual))
        elif kind == "phase_trend":
            expected = check.get("expected")
            region = check.get("band", "mid")
            center = fc if fc is not None else _corner_frequencies(circuit)
            band_spec = _phase_band(center, region)
            summary = linsolve.phase_summary({"S": S, "freqs_hz": freqs}, band=band_spec)
            if not summary.get("available"):
                failures.append("phase_trend(%s)：无法计算相位摘要" % region)
            elif summary["phase_trend"] != expected:
                failures.append("phase_trend(%s)：声明 %s，实得 %s（Δφ=%.1f°）" % (
                    region, expected, summary["phase_trend"], summary["s21_unwrapped_delta_deg"]))
        elif kind in ("s21_min_db", "s21_max_db", "s11_max_db", "gd_flatness_ns"):
            lo, hi = float(check["f_low_hz"]), float(check["f_high_hz"])
            mask = (freqs >= lo) & (freqs <= hi)
            limit = float(check["value"])
            if int(mask.sum()) < 2:
                failures.append("%s：频段 %.6g~%.6g Hz 内求解网格点不足" % (kind, lo, hi))
            elif kind == "s21_min_db":
                actual = float(db[mask].min())
                if actual < limit:
                    failures.append("%s：频段内 min|S21|=%.2f dB 低于下限 %.2f dB" % (
                        kind, actual, limit))
            elif kind == "s21_max_db":
                actual = float(db[mask].max())
                if actual > limit:
                    failures.append("%s：频段内 max|S21|=%.2f dB 高于上限 %.2f dB" % (
                        kind, actual, limit))
            elif kind == "s11_max_db":
                actual = float(db11[mask].max())
                if actual > limit:
                    failures.append("%s：频段内 max|S11|=%.2f dB 高于上限 %.2f dB" % (
                        kind, actual, limit))
            else:                                      # gd_flatness_ns：群时延峰峰平坦度
                omega = TWO_PI * freqs[mask]
                phi = np.unwrap(np.angle(s21[mask]))
                with np.errstate(divide="ignore", invalid="ignore"):
                    gd_ns = -np.gradient(phi, omega) * 1e9
                gd_finite = gd_ns[np.isfinite(gd_ns)]
                if gd_finite.size < 2:
                    failures.append("%s：频段内无法计算群时延" % kind)
                else:
                    actual = float(gd_finite.max() - gd_finite.min())
                    if actual > limit:
                        failures.append("%s：频段内群时延峰峰 %.4f ns 高于上限 %.4f ns" % (
                            kind, actual, limit))
        elif kind == "k_min":
            delta = s11 * s22 - s12 * s21
            with np.errstate(divide="ignore", invalid="ignore"):
                k = (1.0 - np.abs(s11) ** 2 - np.abs(s22) ** 2 + np.abs(delta) ** 2) \
                    / (2.0 * np.abs(s12 * s21))
            k_finite = k[np.isfinite(k)]
            limit = float(check["value"])
            if k_finite.size == 0:
                failures.append("k_min：无法计算稳定系数 K")
            else:
                actual = float(k_finite.min())
                if actual < limit:
                    failures.append("k_min：全频段最小 K=%.3f 低于下限 %.3f" % (actual, limit))
        else:
            failures.append("未知的检查类型 %r" % kind)
    return failures, checked


class TestBehaviorCards(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.library = topology_lib.load_library()

    def _solve_default(self, entry):
        circuit = topology_lib.instantiate(entry, _defaults(entry))
        ok, problems = circuit_ir.validate_ir(circuit)
        self.assertTrue(ok, msg="%s：%s" % (entry["id"], circuit_ir.format_problems(problems)))
        fc = _corner_frequencies(circuit)
        freqs = np.logspace(math.log10(fc) - 4.0, math.log10(fc) + 4.0, 1601)
        return circuit, freqs, linsolve.solve(circuit, freqs)["S"]

    def test_every_entry_solves(self):
        self.assertGreaterEqual(len(self.library), 38)
        for eid in sorted(self.library):
            with self.subTest(entry=eid):
                _circuit, _freqs, S = self._solve_default(self.library[eid])
                self.assertTrue(np.all(np.isfinite(S)), msg="%s 的求解结果含 NaN/Inf" % eid)

    def test_every_declared_check_holds(self):
        total, checked, phase_checked = 0, 0, 0
        numeric_checked = {k: 0 for k in
                           ("s21_min_db", "s21_max_db", "s11_max_db", "gd_flatness_ns", "k_min")}
        for eid in sorted(self.library):
            entry = self.library[eid]
            if entry.get("ports", 2) < 2:
                continue                               # 单端口条目没有通路可查
            circuit, freqs, S = self._solve_default(entry)
            fc = _corner_frequencies(circuit)
            failures, count = _verify(entry, circuit, freqs, S, fc=fc)
            for c in entry.get("behavior", {}).get("checks", []):
                if c.get("type") == "phase_trend":
                    phase_checked += 1
                elif c.get("type") in numeric_checked:
                    numeric_checked[c["type"]] += 1
            checked += count
            total += 1
            self.assertEqual(failures, [], msg="%s 的行为卡与数值结果不符" % eid)
        self.assertGreaterEqual(checked, 130, msg="行为卡检查数量太少，测试可能没有覆盖到")
        self.assertGreaterEqual(phase_checked, 15, msg="相位行为卡检查数量太少")
        for kind, count in numeric_checked.items():
            self.assertGreaterEqual(count, 2, msg="%s 数值检查覆盖不足" % kind)

    def test_passive_entries_are_reciprocal_and_lossless_bounded(self):
        for eid in sorted(self.library):
            entry = self.library[eid]
            kinds = {el["kind"] for el in entry["circuit"]["elements"]}
            if kinds & {"FET3", "BJT3", "VCCS", "S1P", "S2P"} or entry.get("ports", 2) < 2:
                continue                               # 有源或带数据文件的条目不查这条
            with self.subTest(entry=eid):
                _circuit, _freqs, S = self._solve_default(entry)
                self.assertLess(np.max(np.abs(S[:, 0, 1] - S[:, 1, 0])), 1e-9, "无源网络必须互易")
                self.assertLess(float(np.max(np.abs(S))), 1.0 + 1e-9, "无源网络不能放大")

    def test_seeds_give_working_circuits(self):
        for eid in sorted(self.library):
            entry = self.library[eid]
            for seed in entry.get("seeds") or []:
                context = {}
                for name in seed.get("when") or []:
                    context[name] = {"f0": 1e9, "fc": 1e9, "f_low": 88e6, "Rv": 12.5,
                                     "Zs": 50.0, "ZL": 100.0, "Z0": 50.0, "A_dB": 6.0,
                                     "Vcc": 5.0, "Ic": 5e-3, "beta": 100.0, "Zch": 25.0,
                                     "BW": 1e8, "Q": 10.0, "ripple": 0.1}.get(name, 1.0)
                with self.subTest(entry=eid, seed=seed.get("id")):
                    values = topology_lib.seed_values(entry, seed["id"], context)
                    circuit = topology_lib.instantiate(entry, values)
                    self.assertTrue(circuit_ir.validate_ir(circuit)[0])

    def test_lpf_5th_butterworth_exact_cutoff(self):
        entry = self.library["filter.lpf_5th"]
        values = topology_lib.seed_values(entry, "butterworth_fc", {"fc": 1e9, "Z0": 50.0})
        circuit = topology_lib.instantiate(entry, values)
        res = linsolve.solve(circuit, [0.1e9, 1.0e9, 2.0e9])
        db_s21 = 20.0 * np.log10(np.abs(res["S"][:, 1, 0]))
        self.assertGreater(db_s21[0], -0.01)
        self.assertAlmostEqual(float(db_s21[1]), -3.0103, places=3)
        self.assertLess(db_s21[2], -30.0)


class TestPhaseAndGroupDelay(unittest.TestCase):

    def test_phase_summary_tlin_exact_group_delay(self):
        # 50 Ohm 无耗传输线，在 1 GHz 处电长度 90° → 群时延精确为 0.25 ns
        circuit = {
            "schema": circuit_ir.SCHEMA, "schema_version": circuit_ir.SCHEMA_VERSION,
            "ports": [{"num": 1, "node": "P1", "z0": 50.0}, {"num": 2, "node": "P2", "z0": 50.0}],
            "elements": [{"id": "T1", "kind": "TLIN", "nodes": ["P1", "P2"],
                          "params": {"Z0": 50.0, "E": 90.0, "F": 1e9}}],
        }
        freqs = np.linspace(0.5e9, 2.5e9, 101)
        res = linsolve.solve(circuit, freqs)
        ps = linsolve.phase_summary(res)
        self.assertIs(ps["available"], True)
        self.assertEqual(ps["phase_trend"], "lag")
        self.assertAlmostEqual(ps["s21_unwrapped_delta_deg"], -180.0, places=6)
        self.assertAlmostEqual(ps["group_delay_ns_mean"], 0.25, places=6)
        self.assertAlmostEqual(ps["group_delay_ns_min"], 0.25, places=6)
        self.assertAlmostEqual(ps["group_delay_ns_max"], 0.25, places=6)
        self.assertLess(ps["group_delay_flatness_ns"], 1e-6)

        # 带频段过滤 + freqs_hz 键同样有效
        ps_band = linsolve.phase_summary(
            {"S": res["S"], "freqs_hz": res["freq"]},
            band={"start": 1.0, "stop": 2.0, "unit": "GHz"},
        )
        self.assertIs(ps_band["available"], True)
        self.assertAlmostEqual(ps_band["s21_unwrapped_delta_deg"], -90.0, places=6)
        self.assertAlmostEqual(ps_band["s21_phase_deg_start"], -90.0, places=6)
        self.assertAlmostEqual(ps_band["s21_phase_deg_mid"], -135.0, places=6)
        self.assertAlmostEqual(abs(ps_band["s21_phase_deg_stop"]), 180.0, places=6)

    def test_phase_summary_lead_flat_1port_and_single_point(self):
        # 合成相位超前曲线（相位随频率增加 +45°）
        freqs = np.linspace(1e9, 2e9, 21)
        phi = np.radians(np.linspace(0.0, 45.0, 21))
        S_lead = np.zeros((21, 2, 2), dtype=complex)
        S_lead[:, 1, 0] = np.exp(1j * phi)
        ps_lead = linsolve.phase_summary({"S": S_lead, "freqs_hz": freqs})
        self.assertEqual(ps_lead["phase_trend"], "lead")
        self.assertAlmostEqual(ps_lead["s21_unwrapped_delta_deg"], 45.0, places=6)

        # 纯电阻衰减器：相位平坦
        att = topology_lib.instantiate("attenuator.pi")
        ps_flat = linsolve.phase_summary(linsolve.solve(att, freqs))
        self.assertEqual(ps_flat["phase_trend"], "flat")
        self.assertAlmostEqual(ps_flat["s21_unwrapped_delta_deg"], 0.0, places=6)

        # 单端口返回 available=False
        one_port = topology_lib.instantiate("feed.rf_choke_bypass")
        self.assertEqual(linsolve.phase_summary(linsolve.solve(one_port, freqs)),
                         {"available": False})

        # 单频点：安全处理 len(freqs) < 2
        ps_one = linsolve.phase_summary(linsolve.solve(att, [1e9]))
        self.assertIs(ps_one["available"], True)
        self.assertEqual(ps_one["phase_trend"], "flat")
        self.assertIsNone(ps_one["group_delay_ns_mean"])
        self.assertIsNone(ps_one["group_delay_ns_min"])
        self.assertIsNone(ps_one["group_delay_ns_max"])
        self.assertIsNone(ps_one["group_delay_flatness_ns"])

    def test_to_traces_and_evaluate_metrics_phase_and_gd(self):
        import design_job
        circuit = {
            "schema": circuit_ir.SCHEMA, "schema_version": circuit_ir.SCHEMA_VERSION,
            "ports": [{"num": 1, "node": "P1", "z0": 50.0}, {"num": 2, "node": "P2", "z0": 50.0}],
            "elements": [{"id": "T1", "kind": "TLIN", "nodes": ["P1", "P2"],
                          "params": {"Z0": 50.0, "E": 90.0, "F": 1e9}}],
        }
        freqs = np.linspace(0.5e9, 1.5e9, 101)
        res = linsolve.solve(circuit, freqs)
        traces = linsolve.to_traces(res)
        for key in ("phase_deg(S(2,1))", "phase_deg(S(1,1))", "gd_ns(S(2,1))"):
            self.assertIn(key, traces)
        self.assertEqual(traces["phase_deg(S(2,1))"]["y_unit"], "deg")
        self.assertEqual(traces["gd_ns(S(2,1))"]["y_unit"], "ns")

        band = design_job.normalize_band({"start": 0.6, "stop": 1.4, "unit": "GHz"})
        report = linsolve.evaluate_metrics(
            res,
            [
                {"id": "gd_mean", "kind": "mean_in_band", "expr": "gd_ns(S(2,1))",
                 "target": 0.2, "unit": "ns", "comparator": ">="},
                {"id": "gd_flat", "kind": "flatness_in_band", "expr": "gd_ns(S(2,1))",
                 "target": 0.01, "unit": "ns", "comparator": "<="},
                {"id": "phi_1g", "kind": "value_at", "expr": "phase_deg(S(2,1))",
                 "at_hz": 1.0e9, "target": -95.0, "unit": "deg", "comparator": ">="},
            ],
            band,
        )
        self.assertEqual(report["summary"]["n_passed"], 3)
        self.assertAlmostEqual(report["results"][0]["actual"], 0.25, places=6)
        self.assertLess(report["results"][1]["actual"], 1e-6)
        self.assertAlmostEqual(report["results"][2]["actual"], -90.0, places=6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
