# -*- coding: utf-8 -*-
"""线性电路 IR 测试：校验、规范化、参数覆盖、带单位解析、建图计划转换。

不需要 ADS、纯离线、只依赖标准库。

覆盖：

* **校验**：合法电路通过；未知元件、重复 id、引脚数不符、参数非法、端口编号不连续、
  端口被短接、端口接地、悬空节点、端口未接线、无参考孤岛、元件被短路 —— 各自给出
  正确的 reason；VCCS 的控制端允许与别的引脚同节点。
* **规范化与覆盖**：补默认值、端口排序、不改写输入；覆盖合法/不合法。
* **带单位解析**："50 Ohm"、"1 nH"、"2.2 pF"、"1k"（给量纲）、歧义单位报错。
* **建图计划转换**：R/L/C 梯形、控制器跳过、未知 master 报错、显式忽略、FET 的
  ADS 默认项必须为 0、S1P 相对路径按 base_dir 补全。

运行::

    python -m unittest tests.test_circuit_ir -v
    python tests/test_circuit_ir.py
"""

import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(HERE)
for _p in (ROOT, os.path.join(ROOT, "backend")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import circuit_ir as ci  # noqa: E402


def _port(num, node, z0=50.0):
    return {"num": num, "node": node, "z0": z0}


def _ir(ports, elements):
    return {"schema": ci.SCHEMA, "schema_version": ci.SCHEMA_VERSION,
            "ports": ports, "elements": elements}


def _reasons(ir):
    ok, problems = ci.validate_ir(ir)
    return ok, sorted({p["reason"] for p in problems})


RC_LPF = _ir(
    [_port(1, "P1"), _port(2, "n1")],
    [{"id": "R1", "kind": "R", "nodes": ["P1", "n1"], "params": {"R": 50.0}},
     {"id": "C1", "kind": "C", "nodes": ["n1", "0"], "params": {"C": 20e-12}}])


class TestValidate(unittest.TestCase):

    def test_valid_circuit_passes(self):
        ok, problems = ci.validate_ir(RC_LPF)
        self.assertTrue(ok, problems)

    def test_valid_circuit_with_every_kind(self):
        ir = _ir(
            [_port(1, "P1"), _port(2, "P2")],
            [{"id": "L1", "kind": "L", "nodes": ["P1", "a"], "params": {"L": 1e-9, "R": 1.0}},
             {"id": "T1", "kind": "TLIN", "nodes": ["a", "b"], "params": {}},
             {"id": "Q1", "kind": "FET3", "nodes": ["b", "c", "0"],
              "params": {"gm": 1e-3, "gds": 1e-5, "cgs": 1e-12, "cgd": 1e-13, "cds": 1e-13, "tau": 0.0}},
             {"id": "Q2", "kind": "BJT3", "nodes": ["c", "d", "0"],
              "params": {"gm": 2e-2, "rpi": 1e3, "gce": 1e-5, "cpi": 1e-12, "cmu": 1e-13, "tau": 0.0}},
             {"id": "X1", "kind": "S1P", "nodes": ["d"], "params": {"file": "x.s1p"}},
             {"id": "X2", "kind": "S2P", "nodes": ["d", "e"], "params": {"file": "x.s2p"}},
             {"id": "G1", "kind": "VCCS", "nodes": ["e", "P2", "P2", "e"], "params": {"gm": -1e-3, "tau": 0.0}}])
        ok, problems = ci.validate_ir(ir)
        self.assertTrue(ok, problems)

    def test_unknown_kind(self):
        ir = _ir([_port(1, "P1")], [{"id": "Z1", "kind": "ZZZ", "nodes": ["P1", "0"], "params": {}}])
        self.assertIn("unsupported_kind", _reasons(ir)[1])

    def test_duplicate_id(self):
        ir = _ir([_port(1, "P1")],
                 [{"id": "R1", "kind": "R", "nodes": ["P1", "0"], "params": {"R": 50.0}},
                  {"id": "R1", "kind": "R", "nodes": ["P1", "0"], "params": {"R": 50.0}}])
        self.assertIn("duplicate_id", _reasons(ir)[1])

    def test_wrong_terminal_count(self):
        ir = _ir([_port(1, "P1")], [{"id": "R1", "kind": "R", "nodes": ["P1"], "params": {"R": 50.0}}])
        self.assertIn("bad_nodes", _reasons(ir)[1])
        ir = _ir([_port(1, "P1")], [{"id": "Q1", "kind": "FET3", "nodes": ["P1", "0"],
                                     "params": {"gm": 1e-3}}])
        self.assertIn("bad_nodes", _reasons(ir)[1])

    def test_bad_params(self):
        base = [{"id": "L1", "kind": "L", "nodes": ["P1", "0"], "params": {"L": 1e-9}}]
        for bad in ({"L": 0.0}, {"L": -1e-9}, {"L": float("nan")}, {}, {"L": 1e-9, "R": -1.0},
                    {"L": 1e-9, "Q": 10.0}, {"L": "1 nH"}):
            with self.subTest(params=bad):
                ir = _ir([_port(1, "P1")], [dict(base[0], params=bad)])
                self.assertIn("bad_param", _reasons(ir)[1])

    def test_port_rules(self):
        self.assertIn("bad_ports", _reasons(_ir([_port(2, "P1")], []))[1])          # 编号不从 1 起
        self.assertIn("bad_port_node", _reasons(_ir([_port(1, "a"), _port(2, "a")], []))[1])
        self.assertIn("bad_port_node", _reasons(_ir([_port(1, "0")], []))[1])      # 端口接地
        self.assertIn("bad_ports", _reasons(_ir([_port(1, "P1", 0.0)], []))[1])    # z0 必须 > 0

    def test_floating_node(self):
        ir = _ir([_port(1, "P1")], [{"id": "L1", "kind": "L", "nodes": ["P1", "orphan"],
                                     "params": {"L": 1e-9}}])
        self.assertIn("floating_node", _reasons(ir)[1])

    def test_port_not_connected(self):
        ir = _ir([_port(1, "P1"), _port(2, "P2")],
                 [{"id": "C1", "kind": "C", "nodes": ["P1", "0"], "params": {"C": 1e-12}}])
        self.assertIn("port_not_connected", _reasons(ir)[1])

    def test_floating_subcircuit(self):
        ir = _ir([_port(1, "P1")],
                 [{"id": "L1", "kind": "L", "nodes": ["x", "y"], "params": {"L": 1e-9}},
                  {"id": "C1", "kind": "C", "nodes": ["y", "x"], "params": {"C": 1e-12}}])
        self.assertIn("floating_subcircuit", _reasons(ir)[1])

    def test_shorted_element_rejected_but_vccs_control_may_repeat(self):
        ir = _ir([_port(1, "P1")], [{"id": "C1", "kind": "C", "nodes": ["P1", "P1"],
                                     "params": {"C": 1e-12}}])
        self.assertIn("bad_nodes", _reasons(ir)[1])
        ok = ci.validate_ir(RC_LPF)
        self.assertTrue(ok[0])
        vccs = _ir([_port(1, "P1"), _port(2, "P2")],
                   [{"id": "G1", "kind": "VCCS", "nodes": ["P1", "P2", "P2", "P1"], "params": {"gm": 1e-3}}])
        self.assertTrue(ci.validate_ir(vccs)[0])
        shorted = _ir([_port(1, "P1"), _port(2, "P2")],
                      [{"id": "G1", "kind": "VCCS", "nodes": ["P1", "P1", "P2", "P1"], "params": {"gm": 1e-3}}])
        self.assertIn("bad_nodes", _reasons(shorted)[1])

    def test_not_a_dict(self):
        ok, problems = ci.validate_ir("nope")
        self.assertFalse(ok)
        self.assertEqual(problems[0]["reason"], "bad_type")


class TestNormalizeAndOverrides(unittest.TestCase):

    def test_normalize_fills_defaults_and_sorts_ports(self):
        ir = _ir([{"num": 2, "node": "P2"}, {"num": 1, "node": "P1"}],
                 [{"id": "L1", "kind": "L", "nodes": ["P1", "a"], "params": {"L": 1e-9}},
                  {"id": "T1", "kind": "TLIN", "nodes": ["a", "P2"], "params": {"E": 45.0}},
                  {"id": "X1", "kind": "S1P", "nodes": ["a"], "params": {"file": " x.s1p "}}])
        out = ci.normalize_ir(ir)
        self.assertEqual([p["num"] for p in out["ports"]], [1, 2])
        self.assertEqual(out["ports"][0]["z0"], 50.0)
        by_id = {el["id"]: el for el in out["elements"]}
        self.assertEqual(by_id["L1"]["params"], {"L": 1.0e-9, "R": 0.0})
        self.assertEqual(by_id["T1"]["params"], {"Z0": 50.0, "E": 45.0, "F": 1e9, "A": 0.0})
        self.assertEqual(by_id["X1"]["params"], {"file": "x.s1p", "z0": None, "interp": "magphase"})

    def test_normalize_does_not_mutate_input(self):
        import copy
        original = copy.deepcopy(RC_LPF)
        ci.normalize_ir(RC_LPF)
        ci.apply_overrides(RC_LPF, {"R1": {"R": 75.0}})
        self.assertEqual(RC_LPF, original)

    def test_require_valid_ir_raises_with_reason(self):
        with self.assertRaises(ci.CircuitIRError) as ctx:
            ci.require_valid_ir(_ir([_port(1, "P1")], []))
        self.assertEqual(ctx.exception.reason, "port_not_connected")
        self.assertIn("端口", ci.format_problems(ctx.exception.context.get("problems") or []))

    def test_apply_overrides(self):
        out = ci.apply_overrides(RC_LPF, {"R1": {"R": 75.0}, "C1": {"C": 10e-12}})
        by_id = {el["id"]: el["params"] for el in out["elements"]}
        self.assertEqual(by_id["R1"]["R"], 75.0)
        self.assertEqual(by_id["C1"]["C"], 10e-12)
        self.assertEqual(ci.apply_overrides(RC_LPF, None)["elements"][0]["params"]["R"], 50.0)

    def test_apply_overrides_errors(self):
        for overrides, reason in (({"NOPE": {"R": 1.0}}, "bad_param"),
                                  ({"R1": {"NOPE": 1.0}}, "bad_param"),
                                  ({"R1": {"R": -1.0}}, "bad_param"),
                                  ({"R1": "50"}, "bad_param")):
            with self.subTest(overrides=overrides):
                with self.assertRaises(ci.CircuitIRError) as ctx:
                    ci.apply_overrides(RC_LPF, overrides)
                self.assertEqual(ctx.exception.reason, reason)


class TestParseQuantity(unittest.TestCase):

    def test_common_forms(self):
        cases = [("50 Ohm", None, 50.0), ("1 nH", None, 1e-9), ("2.2pF", None, 2.2e-12),
                 ("1.5E3", None, 1500.0), ("2.5d-3", None, 2.5e-3), (7, None, 7.0),
                 ("10 n", "inductance", 10e-9), ("2 p", "capacitance", 2e-12),
                 ("50", "resistance", 50.0), ("1k", "resistance", 1e3),
                 ("1meg", "resistance", 1e6), ("100 MHz", None, 1e8), ("2 mS", None, 2e-3),
                 ("90 deg", "angle", 90.0), ("56.8 psec", None, 56.8e-12),
                 ("10 µH", None, 10e-6), ("5 Ω", None, 5.0),
                 # fF（飞法）：小于 1 pF 的电容经 ir_to_ads.format_eng 会写成这种形式。
                 # 2026-11-30 回归：此前 "433 fF" 被静默解析成 433 F（差 10^15）
                 ("433.423 fF", "capacitance", 433.423e-15),
                 ("814.015fF", "capacitance", 814.015e-15),
                 ("1 fF", None, 1e-15),
                 ("0.5 fF", None, 5e-16),
                 ("1 fFarad", None, 1e-15), ("2.5 ffarads", "capacitance", 2.5e-15),
                 ("800 pH", None, 8e-10),
                 # 法拉的既有写法不受影响
                 ("5 F", "capacitance", 5.0), ("5 f", "capacitance", 5.0),
                 ("2.5 farads", "capacitance", 2.5), ("0.5 pF", "capacitance", 5e-13),
                 ("0.433423 pF", "capacitance", 4.33423e-13)]
        for text, quantity, expected in cases:
            with self.subTest(text=text):
                self.assertAlmostEqual(ci.parse_quantity(text, quantity), expected, delta=abs(expected) * 1e-12)

    def test_ambiguous_or_bad(self):
        for text, quantity in (("k", None), ("s", None), ("abc", None), ("1 lightyear", None),
                               (float("inf"), None), (True, None), ("L1", None), ("50", "nope"),
                               ("1 fF", "inductance"), ("1 fFarad", "inductance")):
            with self.subTest(text=text):
                with self.assertRaises(ci.CircuitIRError) as ctx:
                    ci.parse_quantity(text, quantity)
                self.assertEqual(ctx.exception.reason, "bad_param")


class TestFromBuildPlan(unittest.TestCase):

    def _ladder_plan(self):
        return {
            "cell": "rc_lpf",
            "instances": [
                {"name": "P1", "master": "ads_simulation:TermG", "params": {"Num": 1, "Z": "50 Ohm"}},
                {"name": "P2", "master": "ads_simulation:TermG", "params": {"Num": 2}},
                {"name": "R1", "master": "ads_rflib:R", "params": {"R": "50 Ohm", "Noise": "yes"}},
                {"name": "C1", "master": "ads_rflib:C", "params": {"C": "20 pF"}},
                {"name": "GND1", "master": "ads_rflib:GROUND"},
                {"name": "SP1", "master": "ads_simulation:S_Param", "params": {"Start": "0.1 GHz"}},
                {"name": "VAR1", "master": "ads_datacmps:VAR", "params": {"x": "1"}},
            ],
            "connections": [
                {"a": ["P1", 1], "b": ["R1", 1]},
                {"a": ["R1", 2], "b": ["P2", 1]},
                {"a": ["R1", 2], "b": ["C1", 1]},
                {"a": ["C1", 2], "b": ["GND1", 1]},
            ]}

    def test_ladder(self):
        ir = ci.from_build_plan(self._ladder_plan())
        self.assertEqual(ir["name"], "rc_lpf")
        self.assertEqual([(p["num"], p["node"], p["z0"]) for p in ir["ports"]],
                         [(1, "P1", 50.0), (2, "P2", 50.0)])
        by_id = {el["id"]: el for el in ir["elements"]}
        self.assertEqual(set(by_id), {"R1", "C1"})
        self.assertEqual(by_id["R1"], {"id": "R1", "kind": "R", "nodes": ["P1", "P2"],
                                       "params": {"R": 50.0}})
        self.assertEqual(by_id["C1"], {"id": "C1", "kind": "C", "nodes": ["P2", "0"],
                                       "params": {"C": 20e-12, "R": 0.0}})
        self.assertTrue(ci.validate_ir(ir)[0])

    def test_unknown_master_raises(self):
        plan = self._ladder_plan()
        plan["instances"].append({"name": "ML1", "master": "ads_tlines:MLIN",
                                  "params": {"W": "1 mm", "L": "10 mm"}})
        with self.assertRaises(ci.CircuitIRError) as ctx:
            ci.from_build_plan(plan)
        self.assertEqual(ctx.exception.reason, "unknown_master")
        self.assertEqual(ctx.exception.context.get("master"), "ads_tlines:MLIN")
        plan["instances"][-1]["params"]["_M"] = 1
        ok = ci.from_build_plan(plan, ignore_masters=("ads_tlines:MLIN",))
        self.assertTrue(ci.validate_ir(ok)[0])

    def test_bad_plan_shapes(self):
        for plan in ({}, {"instances": []}, {"instances": [{"name": "R1"}], "connections": []},
                     self._ladder_plan() | {"connections": [{"a": ["NOPE", 1], "b": ["P1", 1]}]}):
            with self.subTest(plan=str(plan)[:60]):
                with self.assertRaises(ci.CircuitIRError):
                    ci.from_build_plan(plan)

    def test_fet_conversion(self):
        pins = {"G": "15 mS", "T": "56.8 ps", "Cgs": "4.42 pF", "Cdg": "1.74 pF",
                "Cds": "0.0145 pF", "Rds": "15.25 kOhm"}
        def plan(params):
            return {"instances": [
                {"name": "P1", "master": "ads_simulation:TermG", "params": {"Num": 1}},
                {"name": "P2", "master": "ads_simulation:TermG", "params": {"Num": 2}},
                {"name": "G1", "master": "ads_rflib:GROUND"},
                {"name": "Q1", "master": "ads_rflib:FET", "params": params}],
                "connections": [{"a": ["P1", 1], "b": ["Q1", 1]}, {"a": ["P2", 1], "b": ["Q1", 2]},
                                {"a": ["Q1", 3], "b": ["G1", 1]}]}
        with self.assertRaises(ci.CircuitIRError) as ctx:      # ADS 默认项非 0，拒绝静默转换
            ci.from_build_plan(plan(dict(pins)))
        self.assertEqual(ctx.exception.reason, "unsupported_param")
        ir = ci.from_build_plan(plan(dict(pins, Ggs=0, Ri=0, Cdc=0, F=0)))
        fet = {el["id"]: el for el in ir["elements"]}["Q1"]
        self.assertEqual(fet["kind"], "FET3")
        self.assertEqual(fet["nodes"], ["P1", "P2", "0"])
        self.assertAlmostEqual(fet["params"]["gm"], 15e-3, delta=1e-18)
        self.assertAlmostEqual(fet["params"]["gds"], 1.0 / 15250.0, delta=1e-18)
        self.assertAlmostEqual(fet["params"]["tau"], 56.8e-12, delta=1e-24)

    def test_s1p_relative_path_and_reference_pin(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = {"instances": [
                {"name": "P1", "master": "ads_simulation:TermG", "params": {"Num": 1}},
                {"name": "ANT1", "master": "ads_datacmps:S1P",
                 "params": {"File": "data/ant.s1p", "InterpDom": "ID1"}}],
                "connections": [{"a": ["P1", 1], "b": ["ANT1", 1]}]}
            ir = ci.from_build_plan(plan, base_dir=tmp)
            ant = ir["elements"][0]
            self.assertEqual(ant["nodes"], ["P1", "0"])         # 参考脚悬空 = 接地
            self.assertEqual(os.path.normcase(os.path.normpath(ant["params"]["file"])),
                             os.path.normcase(os.path.join(tmp, "data", "ant.s1p")))
            self.assertEqual(ant["params"]["interp"], "ri")


if __name__ == "__main__":
    unittest.main(verbosity=2)
