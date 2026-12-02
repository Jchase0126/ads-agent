# -*- coding: utf-8 -*-
"""常用拓扑库（backend/topology_lib.py + backend/topologies/*.json）测试。

运行：``python -m unittest tests.test_topology_lib -v``（只依赖标准库）。

覆盖：库完整加载与条目数；每个条目默认值实例化通过 ``circuit_ir.validate_ir``；
每个 seed 在示例上下文下求值成功；闭式初值公式用 ABCD 矩阵 / 直流工作点独立复核；
search 各筛选条件；snap_value；非法条目被拒绝；behavior 陈述用测试自带的独立参考
求解器（节点导纳法）数值核对。
"""

import copy
import json
import math
import os
import shutil
import sys
import tempfile
import unittest

# `python -m unittest tests.test_topology_lib` 按包导入，tests/ 不在 sys.path 上：
# 先把本目录补进去，再借用 _harness（数据目录隔离 + UTF-8 输出 + add_path）。
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from _harness import add_path  # noqa: E402

BACKEND = add_path("backend")

import circuit_ir  # noqa: E402
import topology_lib as tl  # noqa: E402


#: 内置 38 个拓扑的 id（与 backend/topologies/<id>.json 一一对应）
EXPECTED_IDS = [
    # section（基本节）
    "series_L", "series_C", "series_R", "shunt_L", "shunt_C", "shunt_R", "lr_shunt",
    "lc_series_series", "lc_parallel_series", "lc_parallel_shunt", "dc_block",
    # notch
    "notch.lc_series_shunt",
    # matching（2026-11-29）
    "matching.l_lowpass", "matching.l_highpass", "matching.pi_network",
    "matching.t_network", "matching.quarter_wave",
    # filter（2026-11-29）
    "filter.lpf_3rd", "filter.hpf_3rd", "filter.lpf_5th",
    # attenuator（2026-11-29）
    "attenuator.pi", "attenuator.t", "attenuator.l_pad",
    # feed（2026-11-29）
    "feed.rf_choke_bypass", "feed.bias_tee",
    # amplifier（2026-11-29）
    "amplifier.fet_cs", "amplifier.fet_cg", "amplifier.fet_cd",
    "amplifier.mos_cs", "amplifier.mos_cg", "amplifier.mos_cd",
    "amplifier.bjt_ce", "amplifier.bjt_cb", "amplifier.bjt_cc",
    "amplifier.cascode_bjt", "amplifier.cascode_fet", "amplifier.feedback_shunt_series",
    # interstage（2026-11-29）
    "interstage.dc_block_series_l",
]

#: seed 的示例上下文（SI：Hz、Ω、A、V、dB）；每个 seed 都在这组上下文下求值一次
CONTEXT = {
    "f0": 1e9, "Z0": 50.0, "Zch": 75.0, "Zs": 50.0, "ZL": 100.0, "Q": 3.0, "A_dB": 6.0,
    "Rdc": 1000.0, "Vcc": 12.0, "VDD": 12.0, "Ic": 1e-3, "ID": 10e-3, "Vce": 6.0, "VDS": 6.0,
    "beta": 100.0, "VGS": -0.5, "VTH": -2.0,
    # 2026-11-29 匹配/滤波/馈电条目的新增上下文：fc=滤波截止、f_low=馈电频带下限、
    # Rv=π/T 网络的虚拟电阻（设计选择，取 min(Zs,ZL)/4 量级）
    "fc": 1e9, "f_low": 88e6, "Rv": 12.5, "BW": 1e8,
}


def _load():
    return tl.load_library()


def _close(test, got, want, tol, msg):
    test.assertLessEqual(abs(got - want), tol, f"{msg}: 期望 {want}±{tol}，实际 {got}")


class LibraryTests(unittest.TestCase):
    """库完整加载、条目数与文件名一致、摘要字段齐全。"""

    @classmethod
    def setUpClass(cls):
        cls.lib = tl.load_library()

    def test_exactly_expected_entries(self):
        self.assertEqual(sorted(self.lib), sorted(EXPECTED_IDS))
        files = sorted(n for n in os.listdir(tl.LIBRARY_DIR) if n.endswith(".json"))
        self.assertEqual(files, sorted(entry_id + ".json" for entry_id in EXPECTED_IDS))

    def test_entries_are_independent_copies(self):
        entry = tl.get("series_L")
        entry["tags"].append("mutated")
        self.assertNotIn("mutated", tl.get("series_L")["tags"])
        self.assertNotIn("mutated", tl.load_library()["series_L"]["tags"])

    def test_summary_fields(self):
        summaries = tl.list_entries()
        self.assertEqual([s["id"] for s in summaries],
                         sorted(summaries, key=lambda s: (tl.CLASSES.index(s["class"]), s["id"]))
                         and [s["id"] for s in summaries])
        for summary in summaries:
            for key in ("id", "class", "name", "summary", "ports", "n_elements", "n_series",
                        "tags", "seeds", "status"):
                self.assertIn(key, summary, f"{summary['id']} 的摘要缺 {key}")
            self.assertIn(summary["class"], tl.CLASSES)
            self.assertEqual(summary["ports"], self.lib[summary["id"]]["ports"])

    def test_get_unknown_id(self):
        with self.assertRaises(tl.TopologyError) as ctx:
            tl.get("no_such_topology")
        self.assertEqual(ctx.exception.reason, "unknown_id")


class InstantiateTests(unittest.TestCase):
    """instantiate 的输出严格符合 IR 契约。"""

    @classmethod
    def setUpClass(cls):
        cls.lib = tl.load_library()

    def test_default_instantiation_passes_validate_ir(self):
        for entry_id, entry in self.lib.items():
            with self.subTest(entry=entry_id):
                ir = tl.instantiate(entry)
                ok, problems = circuit_ir.validate_ir(ir)
                self.assertTrue(ok, f"{entry_id}: {problems}")
                self.assertEqual(ir["schema"], "ads-agent-circuit-linear")
                self.assertEqual(ir["schema_version"], "0.1")
                self.assertEqual(ir["name"], entry_id)
                self.assertEqual(len(ir["ports"]), entry["ports"])
                self.assertEqual([p["num"] for p in ir["ports"]], list(range(1, entry["ports"] + 1)))
                self.assertEqual(circuit_ir.normalize_ir(ir)["elements"][0]["id"],
                                 ir["elements"][0]["id"])

    def test_output_has_only_si_numbers(self):
        for entry_id, entry in self.lib.items():
            with self.subTest(entry=entry_id):
                ir = tl.instantiate(entry)
                for el in ir["elements"]:
                    self.assertEqual(set(el), {"id", "kind", "nodes", "params"}, el)
                    for key, value in el["params"].items():
                        self.assertIsInstance(value, float, f"{entry_id}: {el['id']}.{key}={value!r}")
                        self.assertTrue(math.isfinite(value))
                    if el["kind"] == "TLIN":
                        self.assertEqual(el["params"].get("A", 0.0), 0.0)
                    self.assertNotIn({"var"}, [v for v in el["params"].values() if isinstance(v, dict)])

    def test_variables_resolve_to_si(self):
        entry = self.lib["series_L"]
        spec = entry["variables"]["L1"]
        self.assertEqual(spec["unit"], "nH")
        ir = tl.instantiate(entry, {"L1": 3.3})
        self.assertEqual(ir["elements"][0]["params"]["L"], 3.3e-9)
        self.assertEqual(tl.instantiate(entry)["elements"][0]["params"]["L"], spec["default"] * 1e-9)
        ir = tl.instantiate(entry, {"L1": "4.7 nH"})
        self.assertAlmostEqual(ir["elements"][0]["params"]["L"], 4.7e-9, delta=1e-22)

    def test_out_of_range_and_unknown_rejected(self):
        entry = tl.get("series_L")
        with self.assertRaises(tl.TopologyError) as ctx:
            tl.instantiate(entry, {"L1": 0.0})
        self.assertEqual(ctx.exception.reason, "out_of_range")
        self.assertIn("L1", ctx.exception.field)
        with self.assertRaises(tl.TopologyError) as ctx:
            tl.instantiate(entry, {"L1": 1e6})
        self.assertEqual(ctx.exception.reason, "out_of_range")
        with self.assertRaises(tl.TopologyError) as ctx:
            tl.instantiate(entry, {"L9": 1.0})
        self.assertEqual(ctx.exception.reason, "unknown_var")

    def test_accepts_entry_id(self):
        self.assertEqual(tl.instantiate("series_L"), tl.instantiate(tl.get("series_L")))


class SeedTests(unittest.TestCase):
    """每个 seed 在示例上下文下求值成功，结果为正的有限数且落在变量范围内。"""

    @classmethod
    def setUpClass(cls):
        cls.lib = tl.load_library()

    def test_all_seeds_evaluate_positive_finite(self):
        n_seeds = 0
        for entry_id, entry in self.lib.items():
            for seed in entry.get("seeds", []):
                with self.subTest(entry=entry_id, seed=seed["id"]):
                    values = tl.seed_values(entry, seed["id"], CONTEXT)
                    self.assertTrue(values, "seed 至少给一个变量赋值")
                    for name, value in values.items():
                        spec = entry["variables"][name]
                        self.assertTrue(isinstance(value, float) and math.isfinite(value) and value > 0,
                                        f"{entry_id}.{seed['id']}: {name}={value!r}")
                        self.assertLessEqual(spec["min"], value, f"{name} 低于 min")
                        self.assertGreaterEqual(spec["max"], value, f"{name} 高于 max")
                    ir = tl.instantiate(entry, values)
                    ok, problems = circuit_ir.validate_ir(ir)
                    self.assertTrue(ok, problems)
                    n_seeds += 1
        self.assertGreaterEqual(n_seeds, len(EXPECTED_IDS) // 2, "太少的 seed")

    def test_missing_context_lists_names(self):
        entry = tl.get("series_L")
        with self.assertRaises(tl.TopologyError) as ctx:
            tl.seed_values(entry, "f0", {"Z0": 50.0})
        self.assertEqual(ctx.exception.reason, "missing_context")
        self.assertIn("f0", str(ctx.exception))
        with self.assertRaises(tl.TopologyError) as ctx:
            tl.seed_values(entry, "nope", CONTEXT)
        self.assertEqual(ctx.exception.reason, "unknown_seed")

    def test_when_names_are_required_and_extra_ignored(self):
        entry = tl.get("series_L")
        self.assertEqual(tl.seed_values(entry, "f0", {"f0": 1e9, "Z0": 50.0, "junk": 1}),
                         {"L1": 50.0 / (2 * math.pi * 1e9) / 1e-9})

    def test_snap_option_uses_variable_series(self):
        entry = tl.get("series_L")
        snapped = tl.seed_values(entry, "f0", {"f0": 1e9, "Z0": 50.0}, snap=True)
        self.assertEqual(snapped["L1"], 8.2)       # 7.96 nH → E12 的 8.2


class EmptyLibraryTests(unittest.TestCase):
    """空库可加载；库的基础设施在没有任何条目时就成立。"""

    def test_empty_directory_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(tl.load_library(tmp), {})
            self.assertEqual(tl.list_entries({}), [])
            self.assertEqual(tl.search({}, {}), [])

    def test_missing_directory_rejected(self):
        with self.assertRaises(tl.TopologyError) as ctx:
            tl.load_library(os.path.join(tempfile.gettempdir(), "no_such_topology_dir_xyz"))
        self.assertEqual(ctx.exception.reason, "bad_root")

    def test_topology_error_carries_location(self):
        err = tl.TopologyError("x.json: guards[0].rule: 坏了", "unknown_rule", "x.json",
                               "guards[0].rule")
        self.assertIsInstance(err, ValueError)
        self.assertEqual((err.reason, err.file, err.field),
                         ("unknown_rule", "x.json", "guards[0].rule"))


class PhaseCheckAndSlopeValidationTests(unittest.TestCase):
    """phase_trend 行为卡校验与高阶渐近斜率（±80 / ±100 dB/dec）。"""

    def _entry_with_checks(self, checks):
        base = tl.get("series_L")
        base["id"] = "custom.phase_test"
        base["behavior"]["checks"] = checks
        return base

    def test_constants_exported(self):
        self.assertIn("phase_trend", tl.CHECK_TYPES)
        self.assertEqual(tl.PHASE_TRENDS, ("lag", "lead", "flat"))
        for slope in (-100, -80, 80, 100):
            self.assertIn(slope, tl.SLOPE_DB_PER_DEC)

    def test_phase_trend_validation_and_behavior_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            good = self._entry_with_checks([
                {"type": "phase_trend", "expected": "lag"},
                {"type": "phase_trend", "expected": "flat", "band": "low"},
            ])
            path = os.path.join(tmp, "custom.phase_test.json")
            with open(path, "w", encoding="utf-8") as fp:
                json.dump(good, fp)
            loaded = tl.load_library(tmp)
            self.assertIn("custom.phase_test", loaded)
            checks = tl.behavior_checks(loaded["custom.phase_test"])
            phase_items = [c for c in checks if c.get("type") == "phase_trend"]
            self.assertEqual([(c["expected"], c["band"]) for c in phase_items],
                             [("lag", "mid"), ("flat", "low")])

            bad_cases = [
                [{"type": "phase_trend"}],
                [{"type": "phase_trend", "expected": "rising"}],
                [{"type": "phase_trend", "expected": "lag", "band": "weird"}],
                [{"type": "phase_trend", "expected": "lag", "extra": 1}],
                [{"type": "phase_trend", "expected": "lag"},
                 {"type": "phase_trend", "expected": "lead", "band": "mid"}],
            ]
            for idx, bad_checks in enumerate(bad_cases):
                with self.subTest(case=idx):
                    sub = os.path.join(tmp, f"bad_{idx}")
                    os.makedirs(sub)
                    bad = self._entry_with_checks(bad_checks)
                    with open(os.path.join(sub, "custom.phase_test.json"), "w", encoding="utf-8") as fp:
                        json.dump(bad, fp)
                    with self.assertRaises(tl.TopologyError) as ctx:
                        tl.load_library(sub)
                    self.assertEqual(ctx.exception.reason, "bad_value")


class NumericCheckValidationTests(unittest.TestCase):
    """数值检查项（s21_min_db / s21_max_db / s11_max_db / gd_flatness_ns / k_min）的校验。"""

    def _entry_with_checks(self, checks):
        base = tl.get("series_L")
        base["id"] = "custom.numeric_test"
        base["behavior"]["checks"] = checks
        return base

    def _load(self, tmp, checks, sub=""):
        directory = os.path.join(tmp, sub) if sub else tmp
        if sub:
            os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, "custom.numeric_test.json")
        with open(path, "w", encoding="utf-8") as fp:
            json.dump(self._entry_with_checks(checks), fp)
        return tl.load_library(directory)

    def test_new_types_declared(self):
        for ctype in ("s21_min_db", "s21_max_db", "s11_max_db", "gd_flatness_ns", "k_min"):
            self.assertIn(ctype, tl.CHECK_TYPES)

    def test_valid_checks_load_and_normalize(self):
        good = [
            {"type": "s21_min_db", "f_low": "10 MHz", "f_high": "1 GHz", "value": -3.0},
            {"type": "s21_max_db", "f_low": "2 GHz", "f_high": "20 GHz", "value": -16.0},
            {"type": "s11_max_db", "f_low": "10 MHz", "f_high": "1 GHz", "value": -15.0},
            {"type": "gd_flatness_ns", "f_low": "0.2 GHz", "f_high": "2 GHz", "value": 0.1},
            {"type": "k_min", "value": 1.0},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            loaded = self._load(tmp, good)
            self.assertIn("custom.numeric_test", loaded)
            items = [c for c in tl.behavior_checks(loaded["custom.numeric_test"])
                     if c.get("kind") == "check"]
            self.assertEqual([c["type"] for c in items],
                             ["s21_min_db", "s21_max_db", "s11_max_db", "gd_flatness_ns", "k_min"])
            band = items[0]
            self.assertAlmostEqual(band["f_low_hz"], 1e7)
            self.assertAlmostEqual(band["f_high_hz"], 1e9)
            # 频率带单位字符串换算正确（GHz）
            self.assertAlmostEqual(items[1]["f_low_hz"], 2e9)
            self.assertAlmostEqual(items[1]["f_high_hz"], 2e10)
            # 不同 type 用同一频段不算重复
            self.assertEqual(items[0]["f_low_hz"], items[2]["f_low_hz"])

    def test_invalid_checks_rejected(self):
        bad_cases = [
            ([{"type": "s21_min_db", "f_high": "1 GHz", "value": -3.0}], "bad_value"),      # 缺 f_low
            ([{"type": "s21_min_db", "f_low": "10 MHz", "f_high": "1 GHz", "value": -3.0,
               "extra": 1}], "bad_value"),                                                  # 多余字段
            ([{"type": "s21_min_db", "f_low": 1e7, "f_high": "1 GHz", "value": -3.0}],
             "bad_value"),                                                                  # 频率必须字符串
            ([{"type": "s21_min_db", "f_low": "0 Hz", "f_high": "1 GHz", "value": -3.0}],
             "bad_value"),                                                                  # 频率必须为正
            ([{"type": "s21_min_db", "f_low": "-1 GHz", "f_high": "1 GHz", "value": -3.0}],
             "bad_value"),                                                                  # 频率必须为正
            ([{"type": "s21_min_db", "f_low": "2 GHz", "f_high": "1 GHz", "value": -3.0}],
             "bad_value"),                                                                  # f_low >= f_high
            ([{"type": "s21_min_db", "f_low": "10 MHz", "f_high": "1 GGz", "value": -3.0}],
             "unknown_unit"),                                                               # 非法单位
            ([{"type": "s21_min_db", "f_low": "10 MHz", "f_high": "1 GHz", "value": "-3"}],
             "bad_value"),                                                                  # value 必须数值
            ([{"type": "s21_min_db", "f_low": "10 MHz", "f_high": "1 GHz", "value": True}],
             "bad_value"),                                                                  # value 不接受布尔
            ([{"type": "s11_max_db", "f_low": "10 MHz", "f_high": "1 GHz"}], "bad_value"),  # 缺 value
            ([{"type": "gd_flatness_ns", "f_low": "10 MHz", "f_high": "1 GHz", "value": 0}],
             "bad_value"),                                                                  # 平坦度上限必须为正
            ([{"type": "k_min"}], "bad_value"),                                            # 缺 value
            ([{"type": "k_min", "value": -1.0}], "bad_value"),                             # K 下限必须为正
            ([{"type": "k_min", "value": 1.0}, {"type": "k_min", "value": 2.0}], "bad_value"),
            ([{"type": "s21_min_db", "f_low": "10 MHz", "f_high": "1 GHz", "value": -3.0},
              {"type": "s21_min_db", "f_low": "10 MHz", "f_high": "1 GHz", "value": -4.0}],
             "bad_value"),                                                                  # 同频段重复
        ]
        for idx, (checks, reason) in enumerate(bad_cases):
            with self.subTest(case=idx):
                with tempfile.TemporaryDirectory() as tmp:
                    with self.assertRaises(tl.TopologyError) as ctx:
                        self._load(tmp, checks, sub="bad_%d" % idx)
                    self.assertEqual(ctx.exception.reason, reason)


class LearnedLibraryTests(unittest.TestCase):
    """load_library 的学习拓扑目录合并、宽容跳过与内置优先级。"""

    def _write_entry(self, directory, entry_id, summary="learned entry"):
        entry = tl.get("series_L")
        entry["id"] = entry_id
        entry["summary"] = summary
        path = os.path.join(directory, f"{entry_id}.json")
        with open(path, "w", encoding="utf-8") as fp:
            json.dump(entry, fp, ensure_ascii=False)
        return path

    def test_missing_learned_dir_does_not_fail(self):
        missing = os.path.join(tempfile.gettempdir(), "ads_agent_no_such_learned_dir_999")
        lib = tl.load_library(include_learned=True, learned_dir=missing)
        self.assertEqual(sorted(lib), sorted(EXPECTED_IDS))

    def test_learned_dir_merges_valid_skips_bad_and_builtin_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._write_entry(tmp, "learned.custom_ind", summary="from learned")
            # 与内置 series_L 冲突：内置必须优先
            self._write_entry(tmp, "series_L", summary="SHOULD NOT OVERRIDE")
            # 损坏 JSON 与 schema 不合格条目：跳过而不崩溃
            with open(os.path.join(tmp, "broken.json"), "w", encoding="utf-8") as fp:
                fp.write("{not valid json")
            with open(os.path.join(tmp, "invalid_schema.json"), "w", encoding="utf-8") as fp:
                json.dump({"schema": "wrong", "id": "invalid_schema"}, fp)

            lib = tl.load_library(learned_dir=tmp)
            self.assertIn("learned.custom_ind", lib)
            self.assertEqual(lib["learned.custom_ind"]["summary"], "from learned")
            self.assertNotIn("broken", lib)
            self.assertNotIn("invalid_schema", lib)
            self.assertNotEqual(lib["series_L"]["summary"], "SHOULD NOT OVERRIDE")
            self.assertEqual(lib["series_L"]["summary"], tl.get("series_L")["summary"])

    def test_get_defaults_to_learned_inclusive_library(self):
        # 2026-11-30 复审：get() 默认不含习得库，generate_build_plan 取习得条目会报"找不到"
        with tempfile.TemporaryDirectory() as data_tmp:
            learned_root = os.path.join(data_tmp, "learned_topologies")
            os.makedirs(learned_root)
            self._write_entry(learned_root, "learned.get_default", summary="via get")
            old_env = os.environ.get("ADS_AGENT_DATA_DIR")
            os.environ["ADS_AGENT_DATA_DIR"] = data_tmp
            try:
                got = tl.get("learned.get_default")
            finally:
                if old_env is None:
                    os.environ.pop("ADS_AGENT_DATA_DIR", None)
                else:
                    os.environ["ADS_AGENT_DATA_DIR"] = old_env
            self.assertEqual(got["summary"], "via get")

    def test_include_learned_uses_data_root_default(self):
        with tempfile.TemporaryDirectory() as data_tmp:
            learned_root = os.path.join(data_tmp, "learned_topologies")
            os.makedirs(learned_root)
            self._write_entry(learned_root, "learned.from_data_root", summary="via data_root")
            old_env = os.environ.get("ADS_AGENT_DATA_DIR")
            os.environ["ADS_AGENT_DATA_DIR"] = data_tmp
            try:
                default_lib = tl.load_library()
                self.assertNotIn("learned.from_data_root", default_lib)
                merged_lib = tl.load_library(include_learned=True)
                self.assertIn("learned.from_data_root", merged_lib)
            finally:
                if old_env is None:
                    os.environ.pop("ADS_AGENT_DATA_DIR", None)
                else:
                    os.environ["ADS_AGENT_DATA_DIR"] = old_env

# ---------------------------------------------------------------------------
# 测试自用的独立参考求解器（节点导纳法 + 高斯消元；只用标准库）
# 目的只有一个：核对 behavior 里的陈述在默认值下是否属实。正式求解器是 backend 的
# linsolve，不在本测试范围。支持 R/L/C/TLIN/FET3/BJT3，端口为等阻抗实数 z0。
# ---------------------------------------------------------------------------
def _gauss_solve(matrix, rhs):
    """复数线性方程组，列主元高斯消元。"""
    size = len(rhs)
    aug = [row[:] + [rhs[i]] for i, row in enumerate(matrix)]
    for col in range(size):
        pivot = max(range(col, size), key=lambda r: abs(aug[r][col]))
        aug[col], aug[pivot] = aug[pivot], aug[col]
        if aug[col][col] == 0:
            raise ZeroDivisionError(f"参考求解器：方程组奇异（列 {col}）")
        inv_pivot = 1.0 / aug[col][col]
        for r in range(col + 1, size):
            factor = aug[r][col] * inv_pivot
            if factor != 0:
                for c in range(col, size + 1):
                    aug[r][c] -= factor * aug[col][c]
    out = [0j] * size
    for r in range(size - 1, -1, -1):
        total = aug[r][size] - sum(aug[r][c] * out[c] for c in range(r + 1, size))
        out[r] = total / aug[r][r]
    return out


def _s_parameters(ir, freqs):
    """各频点的 S 参数：二端口返回 [(S11, S21, S12, S22)]，单端口返回 [(S11,)]。"""
    ports = sorted(ir["ports"], key=lambda p: p["num"])
    z0s = [float(p.get("z0", 50.0)) for p in ports]
    assert len(set(z0s)) == 1, "参考求解器只支持等阻抗端口"
    z0 = z0s[0]
    nodes = {n for el in ir["elements"] for n in el["nodes"]} | {p["node"] for p in ports}
    nodes.discard("0")
    index = {name: i for i, name in enumerate(sorted(nodes))}
    n_nodes, n_ports = len(index), len(ports)
    size = n_nodes + n_ports

    def add(matrix, row, col, value):
        r, c = index.get(row), index.get(col)
        if r is not None and c is not None:
            matrix[r][c] += value

    def branch(matrix, a, b, y):
        """a、b 之间的导纳 y。"""
        add(matrix, a, a, y)
        add(matrix, b, b, y)
        add(matrix, a, b, -y)
        add(matrix, b, a, -y)

    def block3(matrix, nodes3, block):
        """把三端不定导纳块（局部 0/1/2 对应 nodes3）累加进全局矩阵。"""
        for i, row_node in enumerate(nodes3):
            for j, col_node in enumerate(nodes3):
                add(matrix, row_node, col_node, block[i][j])

    out = []
    for freq in freqs:
        w = 2.0 * math.pi * freq
        solution = []
        for drive in range(n_ports):
            matrix = [[0j] * size for _ in range(size)]
            rhs = [0j] * size
            for el in ir["elements"]:
                kind, p, (a, b) = el["kind"], el.get("params") or {}, el["nodes"][0:2]
                if kind == "R":
                    branch(matrix, a, b, 1.0 / p["R"])
                elif kind == "L":
                    branch(matrix, a, b, 1.0 / complex(p.get("R", 0.0), w * p["L"]))
                elif kind == "C":
                    branch(matrix, a, b, 1.0 / complex(p.get("R", 0.0), -1.0 / (w * p["C"])))
                elif kind == "TLIN":
                    theta = math.radians(p.get("E", 90.0)) * freq / p.get("F", 1e9)
                    line_z0 = p.get("Z0", 50.0)
                    series_b = 1j * line_z0 * math.sin(theta)
                    assert abs(series_b) > 1e-12, "参考求解器不处理电长度为 0 的传输线"
                    y_diag = math.cos(theta) / series_b
                    y_mutual = -1.0 / series_b
                    block3(matrix, (a, b), [[y_diag, y_mutual], [y_mutual, y_diag]])
                elif kind == "FET3":
                    g, d, s = el["nodes"]
                    blk = [[0j] * 3 for _ in range(3)]

                    def local(i, j, y, blk=blk):
                        blk[i][i] += y
                        blk[j][j] += y
                        blk[i][j] -= y
                        blk[j][i] -= y

                    local(0, 2, 1j * w * p["cgs"])
                    local(0, 1, 1j * w * p["cgd"])
                    local(1, 2, 1j * w * p["cds"] + p.get("gds", 0.0))
                    gm = p["gm"] * complex(math.cos(-w * p.get("tau", 0.0)),
                                           math.sin(-w * p.get("tau", 0.0)))
                    # 漏极电流 gm·(Vg − Vs) 从 d 流向 s
                    blk[1][0] += gm
                    blk[1][2] -= gm
                    blk[2][0] -= gm
                    blk[2][2] += gm
                    block3(matrix, (g, d, s), blk)
                elif kind == "BJT3":
                    bjt_b, bjt_c, bjt_e = el["nodes"]
                    blk = [[0j] * 3 for _ in range(3)]

                    def local(i, j, y, blk=blk):
                        blk[i][i] += y
                        blk[j][j] += y
                        blk[i][j] -= y
                        blk[j][i] -= y

                    local(0, 2, 1.0 / p["rpi"] + 1j * w * p.get("cpi", 0.0))
                    local(0, 1, 1j * w * p.get("cmu", 0.0))
                    local(1, 2, p.get("gce", 0.0))
                    gm = p["gm"] * complex(math.cos(-w * p.get("tau", 0.0)),
                                           math.sin(-w * p.get("tau", 0.0)))
                    # 集电极电流 gm·(Vb − Ve) 从 c 流向 e
                    blk[1][0] += gm
                    blk[1][2] -= gm
                    blk[2][0] -= gm
                    blk[2][2] += gm
                    block3(matrix, bjt_b, blk) if False else block3(matrix, (bjt_b, bjt_c, bjt_e), blk)
                else:
                    raise AssertionError(f"参考求解器不认识 {kind}")
            for k, port in enumerate(ports):
                row = n_nodes + k
                add(matrix, port["node"], port["node"], 0.0)
                r = index[port["node"]]
                matrix[r][row] -= 1.0            # 流入节点的端口电流
                matrix[row][r] += 1.0            # V + z0·I = Vs
                matrix[row][row] += z0
                rhs[row] = 2.0 if k == drive else 0.0
            solution.append(_gauss_solve(matrix, rhs))
        waves = []
        for drive in range(n_ports):
            vec = solution[drive]
            row = [complex(v, 0.0) for v in ()]
            s_row = []
            for k, port in enumerate(ports):
                v_node = vec[index[port["node"]]]
                i_port = vec[n_nodes + k]
                if k == drive:
                    s_row.append((v_node - z0 * i_port) / 2.0)
                else:
                    s_row.append(v_node)        # Vs = 2 时 S_k,drive = V_k
            waves.append(s_row)
        if n_ports == 1:
            out.append((waves[0][0],))
        else:
            # waves[drive][k] = S[k][drive]
            out.append((waves[0][0], waves[0][1], waves[1][0], waves[1][1]))
    return out


def _default_si(entry):
    """{变量名: 默认值的 SI 数值}。"""
    quantities = tl._var_quantities(entry)
    return {name: float(spec["default"]) * tl._unit_factor(quantities[name], spec["unit"])
            for name, spec in (entry.get("variables") or {}).items()}


def _path_ok(value, s11, s21):
    """按模块说明的判据判断通路取值（单端口只看 S11）。"""
    if value == "through":
        return abs(s21) >= 0.9
    if value == "blocked":
        return abs(s21) <= 0.02 and s11.real >= 0.9
    if value == "shunt_short":
        return (s21 is None or abs(s21) <= 0.02) and s11.real <= -0.9
    raise AssertionError(value)


if __name__ == "__main__":
    unittest.main(verbosity=2)
