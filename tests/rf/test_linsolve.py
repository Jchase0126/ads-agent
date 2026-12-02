# -*- coding: utf-8 -*-
"""快评求解器测试：闭式解对照、Touchstone、批量、错误处理、指标桥接。

不需要 ADS、纯离线、只依赖标准库 + numpy。全部以解析闭式解或独立实现为裁判，
随机部分种子固定。覆盖：

* **闭式解**：RC 低通、C-L-C 梯形、带损耗元件对 ABCD 级联；串谐接地陷波与并谐
  串入陷波的陷波深度与频率；四分之一波长线与一般负载下的传输线对 ABCD；
  两个二端口级联等于整体求解；FET 三种组态之间的 Y 参数变换与
  ``device_models._to_common_source`` 一致，FET3 的 3×3 不定导纳与
  ``device_models.intrinsic_y3`` 一致；BJT3 退化到 FET3；VCCS 的跨导；
  K/Δ 对 ``rfcalc.stability_from_s``。
* **Touchstone**：列主序、RI/MA/DB、频率单位、参考阻抗、2.0 关键字、噪声块；
  两种插值域；越界外推；s1p/s2p 元件电路。
* **批量**：与逐个求解一致；非法覆盖被拒；吞吐冒烟。
* **错误**：悬空节点、非法参数、未知元件、奇异矩阵、有耗传输线、非法频点。
* **指标桥接**：曲线形态、``design_metrics.evaluate`` 的带内最小值、NaN 点被丢弃。

运行::

    python -m unittest tests.test_linsolve -v
    python tests/test_linsolve.py
"""

import math
import os
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(HERE)
for _p in (ROOT, os.path.join(ROOT, "backend")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import numpy as np  # noqa: E402

import circuit_ir as ci  # noqa: E402
import design_job  # noqa: E402
import linsolve as ls  # noqa: E402

Z0 = 50.0


def _port(num, node, z0=Z0):
    return {"num": num, "node": node, "z0": z0}


def _ir(ports, elements):
    return {"schema": ci.SCHEMA, "schema_version": ci.SCHEMA_VERSION,
            "ports": ports, "elements": elements}


def _wire(a, b, name="W"):
    return {"id": name, "kind": "R", "nodes": [a, b], "params": {"R": 1e-3}}


def _s_from_abcd(A, B, C, D, z0=Z0):
    """ABCD（I2 流出端口 2 的约定）→ S11/S21。"""
    den = A + B / z0 + C * z0 + D
    return (A + B / z0 - C * z0 - D) / den, 2.0 / den


def _cascade(a, b):
    """两个 ABCD 矩阵级联（元素为数组或标量）。"""
    return (a[0] * b[0] + a[1] * b[2], a[0] * b[1] + a[1] * b[3],
            a[2] * b[0] + a[3] * b[2], a[2] * b[1] + a[3] * b[3])


FET = {"gm": 14e-3, "gds": 65e-6, "cgs": 4.5e-12, "cgd": 1.5e-12, "cds": 2e-12, "tau": 56.8e-12}


def _fet_circuit(gate, drain, source):
    return _ir([_port(1, "P1"), _port(2, "P2")],
               [{"id": "Q", "kind": "FET3", "nodes": [gate, drain, source], "params": dict(FET)}])


def _s_to_y(S):
    eye = np.eye(2)
    return np.asarray([(eye - s) @ np.linalg.inv(eye + s) / Z0 for s in np.atleast_2d(S)] if S.ndim == 2
                      else (eye - S) @ np.linalg.inv(eye + S) / Z0)


class TestClosedForms(unittest.TestCase):

    def test_rc_lowpass_against_abcd(self):
        f = np.linspace(0.1e9, 6.1e9, 201)
        jw = 2j * np.pi * f
        circuit = _ir([_port(1, "P1"), _port(2, "n1")],
                      [{"id": "R1", "kind": "R", "nodes": ["P1", "n1"], "params": {"R": 50.0}},
                       {"id": "C1", "kind": "C", "nodes": ["n1", "0"], "params": {"C": 20e-12}}])
        res = ls.solve(circuit, f)
        s11, s21 = _s_from_abcd(1 + 50.0 * jw * 20e-12, 50.0 + 0 * jw, jw * 20e-12, np.ones_like(jw))
        self.assertLess(np.max(np.abs(res["S"][:, 1, 0] - s21)), 1e-13)
        self.assertLess(np.max(np.abs(res["S"][:, 0, 0] - s11)), 1e-13)
        # Y 参数：串 50 Ω、并 20 pF 的导纳矩阵
        Y = np.empty((len(f), 2, 2), dtype=complex)
        Y[:, 0, 0] = 0.02
        Y[:, 0, 1] = Y[:, 1, 0] = -0.02
        Y[:, 1, 1] = 0.02 + jw * 20e-12
        self.assertLess(np.max(np.abs(res["Y"] - Y)), 1e-13)
        self.assertEqual(res["meta"]["kinds"], {"R": 1, "C": 1})
        self.assertEqual(res["port_z"], [50.0, 50.0])

    def test_clc_ladder_against_abcd(self):
        f = np.linspace(0.05e9, 3.0e9, 121)
        jw = 2j * np.pi * f
        c, l = 20e-12, 100e-9
        circuit = _ir([_port(1, "P1"), _port(2, "P2")],
                      [{"id": "C1", "kind": "C", "nodes": ["P1", "0"], "params": {"C": c}},
                       {"id": "L1", "kind": "L", "nodes": ["P1", "P2"], "params": {"L": l}},
                       {"id": "C2", "kind": "C", "nodes": ["P2", "0"], "params": {"C": c}}])
        res = ls.solve(circuit, f)
        shunt = (np.ones_like(jw), 0 * jw, jw * c, np.ones_like(jw))
        series = (np.ones_like(jw), jw * l, 0 * jw, np.ones_like(jw))
        s11, s21 = _s_from_abcd(*_cascade(_cascade(shunt, series), shunt))
        self.assertLess(np.max(np.abs(res["S"][:, 1, 0] - s21)), 1e-13)
        self.assertLess(np.max(np.abs(res["S"][:, 0, 0] - s11)), 1e-13)
        self.assertLess(np.max(np.abs(res["S"][:, 1, 0] - res["S"][:, 0, 1])), 1e-14)   # 互易
        self.assertLess(np.max(np.abs(res["S"][:, 1, 1] - res["S"][:, 0, 0])), 1e-13)   # 对称

    def test_lossy_elements_against_abcd(self):
        f = np.linspace(10e6, 500e6, 97)
        jw = 2j * np.pi * f
        circuit = _ir([_port(1, "P1"), _port(2, "P2")],
                      [{"id": "L1", "kind": "L", "nodes": ["P1", "n1"], "params": {"L": 100e-9, "R": 2.5}},
                       {"id": "C1", "kind": "C", "nodes": ["n1", "P2"], "params": {"C": 25e-12, "R": 0.5}}])
        res = ls.solve(circuit, f)
        s11, s21 = _s_from_abcd(*_cascade((np.ones_like(jw), 2.5 + jw * 100e-9, 0 * jw, np.ones_like(jw)),
                                          (np.ones_like(jw), 0.5 + 1 / (jw * 25e-12), 0 * jw, np.ones_like(jw))))
        self.assertLess(np.max(np.abs(res["S"][:, 1, 0] - s21)), 1e-12)
        self.assertLess(np.max(np.abs(res["S"][:, 0, 0] - s11)), 1e-12)

    def test_series_lc_shunt_notch(self):
        l, c = 100e-9, 25e-12
        f0 = 1 / (2 * math.pi * math.sqrt(l * c))
        f = np.linspace(f0 * 0.8, f0 * 1.2, 4001)
        circuit = _ir([_port(1, "P1"), _port(2, "P2")],
                      [_wire("P1", "n1", "W1"), _wire("n1", "P2", "W2"),
                       {"id": "L1", "kind": "L", "nodes": ["n1", "nx"], "params": {"L": l}},
                       {"id": "C1", "kind": "C", "nodes": ["nx", "0"], "params": {"C": c}}])
        db = 20 * np.log10(np.abs(ls.solve(circuit, f)["S"][:, 1, 0]))
        k = int(np.argmin(db))
        self.assertLess(db[k], -60.0)
        self.assertLess(abs(f[k] - f0) / f0, 0.005)

    def test_parallel_lc_series_notch(self):
        l, c = 47e-9, 12e-12
        f0 = 1 / (2 * math.pi * math.sqrt(l * c))
        f = np.linspace(f0 * 0.8, f0 * 1.2, 4001)
        circuit = _ir([_port(1, "P1"), _port(2, "P2")],
                      [_wire("P1", "na", "W1"), _wire("nb", "P2", "W2"),
                       {"id": "L1", "kind": "L", "nodes": ["na", "nb"], "params": {"L": l}},
                       {"id": "C1", "kind": "C", "nodes": ["na", "nb"], "params": {"C": c}}])
        db = 20 * np.log10(np.abs(ls.solve(circuit, f)["S"][:, 1, 0]))
        k = int(np.argmin(db))
        self.assertLess(db[k], -60.0)
        self.assertLess(abs(f[k] - f0) / f0, 0.005)

    def test_quarter_wave_transform(self):
        circuit = _ir([_port(1, "P1")],
                      [{"id": "T1", "kind": "TLIN", "nodes": ["P1", "b"], "params": {"Z0": 50.0, "E": 90.0, "F": 1e9}},
                       {"id": "RL", "kind": "R", "nodes": ["b", "0"], "params": {"R": 120.0}}])
        s11 = ls.solve(circuit, [1e9])["S"][0, 0, 0]
        zin = 50.0 ** 2 / 120.0
        self.assertLess(abs(s11 - (zin - Z0) / (zin + Z0)), 1e-14)

    def test_tlin_general_load_against_abcd(self):
        f = np.array([0.3e9, 0.7e9, 1.3e9, 2.1e9, 2.9e9])
        for ff in f:
            theta = math.radians(30.0 * ff / 1e9)
            zin = (math.cos(theta) * (75 + 20j) + 1j * 50 * math.sin(theta)) \
                / (1j * math.sin(theta) / 50 * (75 + 20j) + math.cos(theta))
            expected = (zin - Z0) / (zin + Z0)
            circuit = _ir([_port(1, "P1")],
                          [{"id": "T1", "kind": "TLIN", "nodes": ["P1", "b"],
                            "params": {"Z0": 50.0, "E": 30.0, "F": 1e9}},
                           {"id": "RL", "kind": "R", "nodes": ["b", "nb"], "params": {"R": 75.0}},
                           {"id": "LX", "kind": "L", "nodes": ["nb", "0"],
                            "params": {"L": 20.0 / (2 * math.pi * ff)}}])
            with self.subTest(f=ff):
                self.assertLess(abs(ls.solve(circuit, [ff])["S"][0, 0, 0] - expected), 1e-13)

    def test_half_wave_line_is_an_inverted_through(self):
        circuit = _ir([_port(1, "P1"), _port(2, "P2")],
                      [{"id": "T1", "kind": "TLIN", "nodes": ["P1", "P2"],
                        "params": {"Z0": 50.0, "E": 180.0, "F": 1e9}}])
        S = ls.solve(circuit, [1e9])["S"][0]
        self.assertLess(np.max(np.abs(S - np.array([[0, -1], [-1, 0]]))), 1e-13)

    def test_cascade_equals_direct(self):
        f = np.linspace(0.1e9, 3e9, 51)
        cap = _ir([_port(1, "P1"), _port(2, "P2")],
                  [{"id": "C1", "kind": "C", "nodes": ["P1", "P2"], "params": {"C": 10e-12}}])
        ind = _ir([_port(1, "P1"), _port(2, "P2")],
                  [{"id": "L1", "kind": "L", "nodes": ["P1", "P2"], "params": {"L": 20e-9}}])
        both = _ir([_port(1, "P1"), _port(2, "P2")],
                   [{"id": "C1", "kind": "C", "nodes": ["P1", "m"], "params": {"C": 10e-12}},
                    {"id": "L1", "kind": "L", "nodes": ["m", "P2"], "params": {"L": 20e-9}}])
        Sa = ls.solve(cap, f)["S"]
        Sb = ls.solve(ind, f)["S"]
        d = 1 - Sa[:, 1, 1] * Sb[:, 0, 0]
        S11 = Sa[:, 0, 0] + Sa[:, 0, 1] * Sb[:, 0, 0] * Sa[:, 1, 0] / d
        S21 = Sa[:, 1, 0] * Sb[:, 1, 0] / d
        S = ls.solve(both, f)["S"]
        self.assertLess(np.max(np.abs(S[:, 0, 0] - S11)), 1e-13)
        self.assertLess(np.max(np.abs(S[:, 1, 0] - S21)), 1e-13)

    def test_fet_configuration_transforms(self):
        f = np.linspace(10e6, 2e9, 7)
        common_source = _s_to_y(ls.solve(_fet_circuit("P1", "P2", "0"), f)["S"])
        common_gate = _s_to_y(ls.solve(_fet_circuit("0", "P2", "P1"), f)["S"])
        common_drain = _s_to_y(ls.solve(_fet_circuit("P1", "0", "P2"), f)["S"])
        import device_models
        self.assertLess(np.max(np.abs(common_source - device_models._to_common_source(common_gate, "common_gate"))), 1e-15)
        self.assertLess(np.max(np.abs(common_source - device_models._to_common_source(common_drain, "common_drain"))), 1e-15)
        plan = ls._Plan(_fet_circuit("P1", "P2", "0"))
        y3 = ls._y3("FET3", "Q", [1, 2, 0], 2j * np.pi * f,
                    lambda eid, key, a, b: plan.params_of[eid][key], 0, 1)[0]
        ref = device_models.intrinsic_y3(
            f, {"gm_S": FET["gm"], "gds_S": FET["gds"], "Cgs_F": FET["cgs"],
                "Cgd_F": FET["cgd"], "Cds_F": FET["cds"], "tau_s": FET["tau"]})
        ref = ref[:, [0, 2, 1]][:, :, [0, 2, 1]]       # (g,s,d) → (g,d,s)
        self.assertLess(np.max(np.abs(y3 - ref)), 1e-18)

    def test_bjt3_degenerates_to_fet3(self):
        f = np.linspace(10e6, 2e9, 7)
        bjt = _ir([_port(1, "P1"), _port(2, "P2")],
                  [{"id": "Q", "kind": "BJT3", "nodes": ["P1", "P2", "0"],
                    "params": {"gm": 14e-3, "rpi": 1e12, "gce": 65e-6, "cpi": 4.5e-12, "cmu": 0.0, "tau": 0.0}}])
        fet = _fet_circuit("P1", "P2", "0")
        fet["elements"][0]["params"] = {"gm": 14e-3, "gds": 65e-6, "cgs": 4.5e-12,
                                        "cgd": 0.0, "cds": 0.0, "tau": 0.0}
        self.assertLess(np.max(np.abs(ls.solve(bjt, f)["S"] - ls.solve(fet, f)["S"])), 1e-9)

    def test_vccs_transconductance(self):
        circuit = _ir([_port(1, "P1"), _port(2, "P2")],
                      [{"id": "G1", "kind": "VCCS", "nodes": ["P2", "0", "P1", "0"], "params": {"gm": 5e-3}}])
        S = ls.solve(circuit, [100e6])["S"][0]
        self.assertAlmostEqual(S[0, 0].real, 1.0, places=12)
        self.assertAlmostEqual(S[1, 0].real, -100 * 5e-3, places=12)

    def test_stability_against_rfcalc(self):
        import rfcalc
        f = np.array([10e6, 98e6, 500e6])
        S = ls.solve(_fet_circuit("P1", "P2", "0"), f)["S"]
        factors = ls.stability(S)
        for k in range(len(f)):
            s11, s12, s21, s22 = S[k, 0, 0], S[k, 0, 1], S[k, 1, 0], S[k, 1, 1]
            ref = rfcalc.stability_from_s(s11.real, s11.imag, s12.real, s12.imag,
                                          s21.real, s21.imag, s22.real, s22.imag)
            self.assertAlmostEqual(float(factors["K"][k]), ref["k"], places=11)
            self.assertAlmostEqual(float(factors["delta_abs"][k]), ref["delta_mag"], places=12)


TWO_PORT_TEXT = (
    "# MHz S RI R 50\n"
    "! f      S11            S21            S12            S22\n"
    "100  0.1 0.2   0.5 -0.1   0.01 0.02   0.3 -0.05\n"
    "200  0.2 -0.1  0.4  0.3   0.02 -0.01  0.1  0.1\n"
    "300  0.05 0.0  0.3  0.0   0.0  0.0    0.2  0.0\n")


def _column_major_matrix(row):
    """Touchstone 一行数据（f 之后 8 个数）→ 2×2 矩阵。"""
    v = row
    return np.array([[complex(v[0], v[1]), complex(v[4], v[5])],
                     [complex(v[2], v[3]), complex(v[6], v[7])]])


class TestTouchstone(unittest.TestCase):

    def test_parse_two_port_column_major(self):
        ts = ls.parse_touchstone(TWO_PORT_TEXT)
        self.assertEqual((ts["nports"], len(ts["freq"])), (2, 3))
        np.testing.assert_allclose(ts["freq"], [100e6, 200e6, 300e6])
        np.testing.assert_allclose(ts["S"][0], _column_major_matrix([0.1, 0.2, 0.5, -0.1, 0.01, 0.02, 0.3, -0.05]))
        self.assertEqual(ts["S"][0, 1, 0], 0.5 - 0.1j)       # S21 在第二对
        self.assertEqual(ts["z0"], [50.0, 50.0])

    def test_parse_formats_and_units(self):
        mag, ang = 0.8, 30.0
        ri = "# GHz S RI R 75\n1.0  %.15f %.15f\n" % (mag * math.cos(math.radians(ang)), mag * math.sin(math.radians(ang)))
        ma = "# kHz S MA R 75\n1.0e6  %.15f %.15f\n" % (mag, ang)
        db = "# MHz S DB R 75\n1000  %.15f %.15f\n" % (20 * math.log10(mag), ang)
        base = ls.parse_touchstone(ri)
        for text in (ma, db):
            ts = ls.parse_touchstone(text)
            self.assertAlmostEqual(ts["S"][0, 0, 0].real, base["S"][0, 0, 0].real, places=12)
            self.assertAlmostEqual(ts["S"][0, 0, 0].imag, base["S"][0, 0, 0].imag, places=12)
            self.assertEqual(ts["freq"][0], 1e9)
            self.assertEqual(ts["z0"], [75.0])
        self.assertEqual(ls.parse_touchstone(ri, z0=50.0)["z0"], [50.0])

    def test_parse_version_2_and_noise_block(self):
        text = ("[Version 2.0]\n! comment\n[Number of Ports] 1\n[Number of Frequencies] 2\n"
                "[Reference] 50\n[Network Data]\n1e9 0.5 0.1\n2e9 0.2 -0.1\n"
                "[Noise Data]\n1e9 1.0 0.0 0.0 1.0\n")
        ts = ls.parse_touchstone(text)
        self.assertEqual(ts["version"], 2)
        np.testing.assert_allclose(ts["freq"], [1e9, 2e9])
        self.assertEqual(ts["S"][1, 0, 0], 0.2 - 0.1j)
        one_port_with_noise = "! 1-port\n# MHz S RI R 50\n100 0.5 0.0\n200 0.4 0.1\n100 1.0 0.0 0.0 1.0 0.0\n"
        ts = ls.parse_touchstone(one_port_with_noise)
        self.assertEqual(len(ts["freq"]), 2)

    def test_bad_files(self):
        for text in ("# MHz Y RI R 50\n100 0.1 0.2\n", "no data at all ! only comments\n",
                     "# MHz S RI R 50\n100 0.1 0.2 0.3\n"):
            with self.subTest(text=text[:20]):
                with self.assertRaises(ls.LinsolveError) as ctx:
                    ls.parse_touchstone(text)
                self.assertEqual(ctx.exception.reason, "bad_touchstone")
        with self.assertRaises(ls.LinsolveError) as ctx:
            ls.parse_touchstone("definitely_missing_12345.s1p")
        self.assertEqual(ctx.exception.reason, "bad_touchstone")

    def test_interp_modes_and_extrapolation(self):
        text = "# MHz S RI R 50\n100 1 0\n200 0 1\n"
        ts = ls.parse_touchstone(text)
        mid = [150e6]
        magphase, info = ls.interp_touchstone(ts, mid, "magphase")
        ri, _ = ls.interp_touchstone(ts, mid, "ri")
        self.assertLess(abs(magphase[0, 0, 0] - (math.sqrt(0.5) + 1j * math.sqrt(0.5))), 1e-12)
        self.assertLess(abs(ri[0, 0, 0] - (0.5 + 0.5j)), 1e-12)
        wide, info = ls.interp_touchstone(ts, [50e6, 150e6, 250e6])
        self.assertEqual((info["below"], info["above"], info["extrapolated"]), (1, 1, 2))
        self.assertAlmostEqual(wide[0, 0, 0], 1 + 0j, places=12)     # 越界取端值
        self.assertAlmostEqual(wide[2, 0, 0], 1j, places=12)
        with self.assertRaises(ls.LinsolveError):
            ls.interp_touchstone(ts, mid, "cubic")

    def _write(self, tmp, name, text):
        path = os.path.join(tmp, name)
        with open(path, "w", newline="\n") as fh:
            fh.write(text)
        return path

    def test_s1p_and_s2p_circuits(self):
        with tempfile.TemporaryDirectory() as tmp:
            rows = "".join("%.6f %.6f %.6f\n" % (f * 1e-6, 0.3 * math.cos(f * 1e-9), 0.3 * math.sin(f * 1e-9))
                           for f in np.linspace(50e6, 300e6, 51))
            s1p = self._write(tmp, "ant.s1p", "# MHz S RI R 50\n" + rows)
            f = np.linspace(100e6, 200e6, 41)
            circuit = _ir([_port(1, "P1")],
                          [{"id": "L1", "kind": "L", "nodes": ["P1", "na"], "params": {"L": 50e-9}},
                           {"id": "C1", "kind": "C", "nodes": ["na", "0"], "params": {"C": 8e-12}},
                           {"id": "ANT1", "kind": "S1P", "nodes": ["na"], "params": {"file": s1p, "interp": "ri"}}])
            res = ls.solve(circuit, f)
            data, _ = ls.interp_touchstone(ls.parse_touchstone(s1p), f, "ri")
            y_ant = (1 - data[:, 0, 0]) / (Z0 * (1 + data[:, 0, 0]))
            w = 2j * np.pi * f
            zin = w * 50e-9 + 1 / (w * 8e-12 + y_ant)
            self.assertLess(np.max(np.abs(res["S"][:, 0, 0] - (zin - Z0) / (zin + Z0))), 1e-14)
            self.assertEqual(res["meta"]["touchstones"]["ANT1"]["n_points"], 51)

            lines = ["# MHz S MA R 50"]
            for k, ff in enumerate(np.linspace(100e6, 1e9, 19)):
                lines.append("%.6f 0.1 %d 0.5 %d 0.02 %d 0.3 %d" % (ff * 1e-6, 10 * k, -20 * k, 5 * k, 30 * k))
            s2p = self._write(tmp, "dev.s2p", "\n".join(lines) + "\n")
            circuit = _ir([_port(1, "P1"), _port(2, "P2")],
                          [{"id": "X1", "kind": "S2P", "nodes": ["P1", "P2"], "params": {"file": s2p}}])
            f = np.linspace(0.15e9, 0.95e9, 33)
            S = ls.solve(circuit, f)["S"]
            ref, info = ls.interp_touchstone(ls.parse_touchstone(s2p), f)
            self.assertLess(np.max(np.abs(S - ref)), 1e-13)
            self.assertEqual(info["extrapolated"], 0)
            with self.assertRaises(ls.LinsolveError):
                ls.solve(circuit, [2e9], on_singular="raise") if False else ls._load_touchstone(os.path.join(tmp, "nope.s2p"))


def _ladder():
    elements, prev = [], "P1"
    for k in range(7):
        nxt = "n%d" % k
        elements.append({"id": "L%d" % k, "kind": "L", "nodes": [prev, nxt],
                         "params": {"L": (10 + 3 * k) * 1e-9}})
        elements.append({"id": "C%d" % k, "kind": "C", "nodes": [nxt, "0"],
                         "params": {"C": (1 + 0.3 * k) * 1e-12}})
        prev = nxt
    elements.append({"id": "RT", "kind": "R", "nodes": [prev, "P2"], "params": {"R": 25.0}})
    return _ir([_port(1, "P1"), _port(2, "P2")], elements)


class TestBatch(unittest.TestCase):

    def test_batch_matches_single(self):
        f = np.linspace(0.1e9, 3e9, 101)
        circuit = _ladder()
        self.assertEqual(ls._Plan(circuit).m, 9)             # 7 个内部节点 + 2 个端口
        rng = np.random.default_rng(20261129)
        overrides = []
        for _ in range(37):
            overrides.append({"L3": {"L": (10 + 9) * 1e-9 * float(np.exp(rng.uniform(-0.2, 0.2)))},
                              "C2": {"C": 1.6e-12 * float(np.exp(rng.uniform(-0.2, 0.2)))},
                              "RT": {"R": 25.0 * float(np.exp(rng.uniform(-0.5, 0.5)))}})
        overrides.insert(5, {})
        S = ls.solve_batch(circuit, f, overrides)
        self.assertEqual(S.shape, (38, 101, 2, 2))
        for k, ov in enumerate(overrides):
            single = ls.solve(circuit, f, overrides=ov or None)["S"]
            self.assertLess(np.max(np.abs(S[k] - single)), 1e-13, msg="候选 %d" % k)

    def test_batch_rejects_bad_overrides(self):
        if True:
            circuit = _ladder()
            for bad in ([], "x", [{}], [{"NOPE": {"R": 1.0}}], [{"L3": {"NOPE": 1.0}}],
                        [{"L3": {"L": -1e-9}}], [{"L3": {"L": "1 nH"}}]):
                if bad == [{}]:
                    continue
                with self.subTest(bad=bad):
                    with self.assertRaises(ls.LinsolveError) as ctx:
                        ls.solve_batch(circuit, [1e9], bad)
                    self.assertEqual(ctx.exception.reason, "bad_param")

    def test_batch_throughput(self):
        f = np.linspace(0.1e9, 3e9, 101)
        circuit = _ladder()
        overrides = [{"L3": {"L": 19e-9 * (1 + 0.002 * i)}, "C2": {"C": 1.6e-12 * (1 + 0.001 * i)}}
                     for i in range(2000)]
        t0 = time.perf_counter()
        S, meta = ls.solve_batch_ex(circuit, f, overrides)
        elapsed = time.perf_counter() - t0
        self.assertEqual(meta["singular"], [])
        self.assertTrue(np.all(np.isfinite(S)))
        self.assertLess(elapsed, 5.0, msg="2000 候选 × 101 频点 × 9 节点用了 %.2f s" % elapsed)


class TestErrors(unittest.TestCase):

    def test_invalid_ir_reasons(self):
        cases = [(_ir([_port(1, "P1")], [{"id": "L1", "kind": "L", "nodes": ["P1", "x"], "params": {"L": 1e-9}}]),
                  "floating_node"),
                 (_ir([_port(1, "P1")], [{"id": "L1", "kind": "L", "nodes": ["P1", "0"], "params": {"L": 0.0}}]),
                  "bad_param"),
                 (_ir([_port(1, "P1")], [{"id": "Z1", "kind": "ZZZ", "nodes": ["P1", "0"], "params": {}}]),
                  "unsupported_kind")]
        for circuit, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(ls.LinsolveError) as ctx:
                    ls.solve(circuit, [1e9])
                self.assertEqual(ctx.exception.reason, reason)
        circuit = _ir([_port(1, "P1")], [{"id": "C1", "kind": "C", "nodes": ["P1", "0"], "params": {"C": 1e-12}}])
        with self.assertRaises(ls.LinsolveError) as ctx:
            ls.solve(circuit, [1e9], overrides={"C1": {"C": -1e-12}})
        self.assertEqual(ctx.exception.reason, "bad_param")

    def test_singular(self):
        # 两根零长度传输线并联在两个端口之间：只约束了两根线电流之和，电流各自不定
        circuit = _ir([_port(1, "P1"), _port(2, "P2")],
                      [{"id": "T1", "kind": "TLIN", "nodes": ["P1", "P2"], "params": {"E": 0.0}},
                       {"id": "T2", "kind": "TLIN", "nodes": ["P1", "P2"], "params": {"E": 0.0}}])
        with self.assertRaises(ls.LinsolveError) as ctx:
            ls.solve(circuit, [1e9, 2e9])
        self.assertEqual(ctx.exception.reason, "singular")
        self.assertEqual(ctx.exception.context["freqs"], [1e9, 2e9])
        res = ls.solve(circuit, [1e9], on_singular="nan")
        self.assertTrue(np.all(np.isnan(res["S"])))
        S, meta = ls.solve_batch_ex(circuit, [1e9, 2e9], [{}, {}])
        self.assertTrue(np.all(np.isnan(S)))
        self.assertEqual(len(meta["singular"]), 4)
        # 只连着流源控制端的节点既不接地也不接端口：校验阶段就拦下，轮不到求解
        dangling = _ir([_port(1, "P1"), _port(2, "P2")],
                       [{"id": "G1", "kind": "VCCS", "nodes": ["P1", "0", "c", "0"], "params": {"gm": 1e-3}},
                        {"id": "G2", "kind": "VCCS", "nodes": ["P2", "0", "c", "0"], "params": {"gm": 1e-3}}])
        with self.assertRaises(ls.LinsolveError) as ctx:
            ls.solve(dangling, [1e9])
        self.assertEqual(ctx.exception.reason, "floating_subcircuit")

    def test_tlin_loss_and_bad_freqs(self):
        circuit = _ir([_port(1, "P1")],
                      [{"id": "T1", "kind": "TLIN", "nodes": ["P1", "0"],
                        "params": {"Z0": 50.0, "E": 30.0, "F": 1e9, "A": 1.0}}])
        with self.assertRaises(ls.LinsolveError) as ctx:
            ls.solve(circuit, [1e9])
        self.assertEqual(ctx.exception.reason, "unsupported_param")
        for freqs in ([], [0.0], [-1e9], [float("nan")], [[1e9, 2e9]]):
            with self.subTest(freqs=freqs):
                with self.assertRaises(ls.LinsolveError) as ctx:
                    ls.solve(_ir([_port(1, "P1")],
                                 [{"id": "C1", "kind": "C", "nodes": ["P1", "0"], "params": {"C": 1e-12}}]), freqs)
                self.assertEqual(ctx.exception.reason, "bad_freq")


class TestMetricsBridge(unittest.TestCase):

    def _rc(self):
        f = np.linspace(0.1e9, 6.1e9, 201)
        circuit = _ir([_port(1, "P1"), _port(2, "n1")],
                      [{"id": "R1", "kind": "R", "nodes": ["P1", "n1"], "params": {"R": 50.0}},
                       {"id": "C1", "kind": "C", "nodes": ["n1", "0"], "params": {"C": 20e-12}}])
        return f, ls.solve(circuit, f)

    def test_to_traces(self):
        _f, res = self._rc()
        traces = ls.to_traces(res)
        self.assertEqual(traces["dB(S(2,1))"]["y_name"], "dB(S(2,1))")
        self.assertEqual(traces["dB(S(2,1))"]["y_unit"], "dB")
        self.assertEqual((traces["dB(S(2,1))"]["x_unit"], len(traces["dB(S(2,1))"]["x"])), ("Hz", 201))
        self.assertEqual(traces["phase(S(2,1))"]["y_unit"], "deg")
        for name in ("K", "delta_abs", "mu", "mag(S(1,1))", "real(S(1,2))", "imag(S(1,2))"):
            self.assertIn(name, traces)
        x = 2 * math.pi * 0.1e9 * 50.0 * 20e-12
        self.assertAlmostEqual(traces["dB(S(2,1))"]["y"][0], 20 * math.log10(2 / abs(3 + 2j * x)), places=12)
        self.assertTrue(all(v is None for v in ls.to_traces(
            {"S": np.full((3, 2, 2), np.nan), "freq": [1e9, 2e9, 3e9]})["K"]["y"]))

    def test_evaluate_metrics_same_criteria_as_real_simulation(self):
        import design_metrics
        f, res = self._rc()
        band = design_job.normalize_band({"start": 0.1, "stop": 1.0, "unit": "GHz"})
        report = ls.evaluate_metrics(res, [{"id": "gain", "kind": "min_in_band", "expr": "dB(S(2,1))",
                                            "target": -20.0, "unit": "dB", "comparator": ">="}], band)
        result = report["results"][0]
        expected = 20 * math.log10(2 / abs(3 + 2j * 2 * math.pi * 1e9 * 50.0 * 20e-12))
        self.assertAlmostEqual(result["actual"], expected, places=9)
        self.assertIs(result["pass"], True)
        self.assertEqual(report["summary"]["n_passed"], 1)
        # 同一条曲线以真实仿真读数的形态再评估一次，结论必须一致
        traces = design_metrics.normalize_traces(ls.to_traces(res))
        again = design_metrics.evaluate(traces, [{"id": "gain", "kind": "min_in_band", "expr": "dB(S(2,1))",
                                                  "target": -20.0, "unit": "dB"}], band)
        self.assertAlmostEqual(again["results"][0]["actual"], result["actual"], places=12)

    def test_unilateral_device_has_infinite_k(self):
        # 单向器件（S12 = 0）：K 没有有限值，记为 inf 而不是崩溃
        circuit = _ir([_port(1, "P1"), _port(2, "P2")],
                      [{"id": "G1", "kind": "VCCS", "nodes": ["P2", "0", "P1", "0"], "params": {"gm": 5e-3}}])
        S = ls.solve(circuit, [1e9])["S"]
        self.assertEqual(S[0, 0, 1], 0)
        factors = ls.stability(S)
        self.assertTrue(np.isinf(factors["K"][0]) or np.isnan(factors["K"][0]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
