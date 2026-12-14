"""DDS 数据展示生成器 P0 —— ``dds_display`` 纯逻辑离线测试（不需要 ADS / keysight）。

契约（唯一事实来源）：
``docs/specs/数据展示窗口生成接口契约.md`` §1 / §2 / §3 / §7 用例 1-5。
被测实现由另一名队友并行编写；本文件只按契约断言，不迁就实现细节、不断言私有函数。

运行::

    python -X utf8 -m pytest tests/test_dds_display.py -q
    python -X utf8 tests/test_dds_display.py
"""

import os
import sys
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(HERE)
for _path in (HERE, ROOT, os.path.join(ROOT, "addon", "ads_agent")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

# 契约 §7.5 / §0 铁律 1：下面这行 import 本身就是用例 ——
# 在没有 keysight 包的普通 Python 下，dds_display 顶层只能依赖标准库。
# 若实现把 ``import keysight.ads.dds`` 写在模块顶层，本文件会在收集阶段直接失败。
import dds_display as dd  # noqa: E402


OUT_DIR = os.path.abspath(os.path.join("work", "sim_run"))
DATASET = os.path.join(OUT_DIR, "CG_from_S.ds")

PLOT_KINDS = ("rect", "stacked", "smith", "polar", "list")
REAL_ONLY_KINDS = ("rect", "stacked")
REAL_WRAPPERS = ("dB", "mag", "phase", "real", "imag", "log10", "abs")
MARKER_TYPES = ("NORMAL", "MAX", "MIN", "PEAK", "VALLEY")


def _full_spec(expressions=None, kind="rect", title="S21"):
    """所有字段显式给全，供 check_spec_feasible / 非法输入使用。"""
    if expressions is None:
        expressions = ["dB(S(2,1))"]
    return {
        "version": 1,
        "dataset": DATASET,
        "page": "显示",
        "skeleton": {"kind": "blank", "trim_extra_plots": True},
        "plots": [{
            "kind": kind,
            "title": title,
            "expressions": list(expressions),
            "markers": [],
        }],
        "grid": {"rows": 1, "cols": 1},
        "output": {"dir": OUT_DIR, "name": "CG_from_S_display"},
    }


# ---------------------------------------------------------------------------
# 契约 §1.2 / §7.1 —— 表达式语法转换
# ---------------------------------------------------------------------------
class DatasetVarToExpressionTest(unittest.TestCase):
    def test_brackets_become_parentheses(self):
        self.assertEqual(dd.dataset_var_to_expression("S[2,1]"), "S(2,1)")
        self.assertEqual(dd.dataset_var_to_expression("Y[1,1]"), "Y(1,1)")

    def test_parentheses_form_is_unchanged(self):
        self.assertEqual(dd.dataset_var_to_expression("S(2,1)"), "S(2,1)")
        self.assertEqual(dd.dataset_var_to_expression("dB(S(2,1))"), "dB(S(2,1))")

    def test_independent_variable_is_unchanged(self):
        self.assertEqual(dd.dataset_var_to_expression("freq"), "freq")

    def test_only_data_variable_is_converted_inside_wrapper(self):
        # 只换数据变量 S[2,1] -> S(2,1)，不动函数名 dB
        self.assertEqual(dd.dataset_var_to_expression("dB(S[2,1])"), "dB(S(2,1))")

    def test_wrapper_names_are_not_mangled(self):
        # 契约 §1.2 实现要点：不能全局替换误伤函数名
        self.assertEqual(dd.dataset_var_to_expression("mag(S[1,1])"),
                         "mag(S(1,1))")
        self.assertEqual(dd.dataset_var_to_expression("log10(mag(S[1,1]))"),
                         "log10(mag(S(1,1)))")

    def test_block_qualified_array_index_is_unchanged(self):
        # HB.Zload[0] 的方括号是块内数组下标，本身就是 DDS 表达式语法
        # （真实模板 GS_Mix_DI_Spect.ddt 里逐字写着）。转成 HB.Zload(0)
        # 会让整个表达式引用一个不存在的变量。
        self.assertEqual(dd.dataset_var_to_expression("HB.Zload[0]"),
                         "HB.Zload[0]")


# ---------------------------------------------------------------------------
# 契约 §1.3 / §7.2 —— 实数量判定
# ---------------------------------------------------------------------------
class IsRealValuedTest(unittest.TestCase):
    def test_real_wrappers_are_real(self):
        for wrapper in REAL_WRAPPERS:
            with self.subTest(wrapper=wrapper):
                self.assertTrue(dd.is_real_valued(f"{wrapper}(S(2,1))"))

    def test_bare_s_parameter_is_complex(self):
        self.assertFalse(dd.is_real_valued("S(2,1)"))

    def test_independent_variable_is_real(self):
        self.assertTrue(dd.is_real_valued("freq"))

    def test_nested_wrapper_is_real(self):
        # 契约 §1.3 明确给出 dB(mag(S(1,1))) -> True
        self.assertTrue(dd.is_real_valued("mag(S(1,1))"))
        self.assertTrue(dd.is_real_valued("dB(mag(S(1,1)))"))

    def test_port_impedance_is_real(self):
        # PortZ(1) 是端口阻抗，实数量；rect 图里裸画它不该被复数门禁拦下
        self.assertTrue(dd.is_real_valued("PortZ(1)"))
        self.assertTrue(dd.is_real_valued("real(PortZ(1))"))
        # 但 S/Y 仍是复数，不能连带放宽
        self.assertFalse(dd.is_real_valued("Y(1,1)"))

    def test_dotted_scalar_is_real(self):
        # DC 块的 IC.i / VCE 是实数量，真实模板拿它们直接画 rect
        self.assertTrue(dd.is_real_valued("IC.i"))
        self.assertTrue(dd.is_real_valued("VCE"))


# ---------------------------------------------------------------------------
# 契约 §1.1 / §7.3 —— normalize_spec：默认值补齐 + 非法输入
# ---------------------------------------------------------------------------
class NormalizeSpecDefaultsTest(unittest.TestCase):
    def _minimal(self):
        # 只给必填项：dataset + plots（其余全部走默认值）
        return {
            "dataset": DATASET,
            "plots": [{
                "kind": "rect",
                "title": "S21 (dB)",
                "expressions": ["dB(S(2,1))"],
                "markers": [{"type": "MAX"}, {}],
            }],
        }

    def test_fills_version_skeleton_and_trim_defaults(self):
        norm = dd.normalize_spec(self._minimal())
        self.assertIsInstance(norm, dict)
        self.assertEqual(norm["version"], 1)
        self.assertEqual(norm["skeleton"]["kind"], "blank")
        self.assertIs(norm["skeleton"]["trim_extra_plots"], True)

    def test_fills_marker_defaults_and_auto_names(self):
        norm = dd.normalize_spec(self._minimal())
        markers = norm["plots"][0]["markers"]
        self.assertEqual(markers[0]["type"], "MAX")       # 用户显式值保留
        self.assertEqual(markers[1]["type"], "NORMAL")    # 缺失补 NORMAL
        self.assertEqual(markers[0]["at"], "")
        self.assertEqual(markers[1]["at"], "")
        self.assertEqual([m["name"] for m in markers], ["m1", "m2"])

    def test_fills_output_defaults_from_dataset(self):
        norm = dd.normalize_spec(self._minimal())
        out = norm["output"]
        self.assertEqual(os.path.normcase(os.path.normpath(out["dir"])),
                         os.path.normcase(os.path.normpath(OUT_DIR)))
        self.assertEqual(out["name"], "CG_from_S_display")

    def test_expressions_are_syntax_normalized(self):
        spec = _full_spec(expressions=["S[2,1]", "dB(S[1,1])"])
        norm = dd.normalize_spec(spec)
        self.assertEqual(norm["plots"][0]["expressions"],
                         ["S(2,1)", "dB(S(1,1))"])

    def test_template_kind_keeps_template_name(self):
        spec = _full_spec()
        spec["skeleton"] = {"kind": "template", "template": "SP_NWA_T.ddt"}
        norm = dd.normalize_spec(spec)
        self.assertEqual(norm["skeleton"]["kind"], "template")
        self.assertEqual(norm["skeleton"]["template"], "SP_NWA_T.ddt")
        self.assertIs(norm["skeleton"]["trim_extra_plots"], True)

    def _assert_spec_error(self, spec):
        with self.assertRaises(dd.SpecError) as ctx:
            dd.normalize_spec(spec)
        message = str(ctx.exception)
        self.assertTrue(message and message.strip(), "SpecError 必须带非空消息")
        return message

    def test_missing_dataset_raises(self):
        spec = _full_spec()
        del spec["dataset"]
        message = self._assert_spec_error(spec)
        self.assertIn("dataset", message)

    def test_relative_dataset_raises(self):
        spec = _full_spec()
        spec["dataset"] = "CG_from_S.ds"          # 相对路径
        message = self._assert_spec_error(spec)
        self.assertIn("绝对路径", message)

    def test_empty_or_missing_plots_raise(self):
        spec = _full_spec()
        spec["plots"] = []
        self.assertIn("plots", self._assert_spec_error(spec))
        spec = _full_spec()
        del spec["plots"]
        self._assert_spec_error(spec)             # 缺失同样非法（消息不强制）

    def test_invalid_plot_kind_raises_and_lists_allowed_values(self):
        message = self._assert_spec_error(_full_spec(kind="pie"))
        for allowed in PLOT_KINDS:
            self.assertIn(allowed, message)

    def test_output_name_with_separators_or_empty_raises(self):
        for bad_name in ("CG/from", "CG\\from", "CG:from", ""):
            with self.subTest(name=bad_name):
                spec = _full_spec()
                spec["output"]["name"] = bad_name
                self._assert_spec_error(spec)

    def test_version_other_than_one_raises(self):
        spec = _full_spec()
        spec["version"] = 2
        self._assert_spec_error(spec)

    def test_template_kind_without_template_raises(self):
        spec = _full_spec()
        spec["skeleton"] = {"kind": "template"}
        self._assert_spec_error(spec)

    def test_empty_expressions_raise(self):
        spec = _full_spec(expressions=[])
        self._assert_spec_error(spec)

    def test_invalid_marker_type_raises(self):
        spec = _full_spec()
        spec["plots"][0]["markers"] = [{"type": "BOGUS"}]
        self._assert_spec_error(spec)


# ---------------------------------------------------------------------------
# 契约 §1.4 / §7.4 —— check_spec_feasible
# ---------------------------------------------------------------------------
class CheckSpecFeasibleTest(unittest.TestCase):
    VARIABLES = {"ivars": ["freq"], "dvars": ["S[1,1]", "S[2,1]"]}

    def _check(self, spec, variables):
        result = dd.check_spec_feasible(spec, variables)
        self.assertIsInstance(result, dict)
        for key in ("ok", "problems", "suggestions"):
            self.assertIn(key, result)
        self.assertIsInstance(result["problems"], list)
        self.assertIsInstance(result["suggestions"], list)
        return result

    def test_missing_variable_is_reported(self):
        result = self._check(_full_spec(expressions=["dB(S(3,1))"]),
                             self.VARIABLES)
        self.assertFalse(result["ok"])
        problems = " ".join(str(p) for p in result["problems"])
        self.assertIn("S[3,1]", problems)

    def test_rect_with_complex_expression_is_infeasible(self):
        result = self._check(_full_spec(expressions=["S(2,1)"]), self.VARIABLES)
        self.assertFalse(result["ok"])
        self.assertTrue(result["problems"], "复数表达式必须给出问题说明")
        self.assertTrue(any("dB(" in str(s) for s in result["suggestions"]),
                        f"suggestions 应含 dB( 改写样例: {result['suggestions']}")

    def test_all_valid_spec_is_feasible(self):
        result = self._check(_full_spec(expressions=["dB(S(2,1))"]),
                             self.VARIABLES)
        self.assertTrue(result["ok"])
        self.assertEqual(result["problems"], [])

    def test_dotted_variables_are_not_false_alarms(self):
        # 回归（2026-11-05）：expression_variable_refs 早先把 IC.i 拆成
        # ["IC","i"]，导致整份 DC 规格在渲染前就被判"变量不存在"。真实
        # 模板 DC_BJT_T.ddt / BJT_curve_tracer.ddt 用的正是 IC.i。
        variables = list(self.VARIABLES) + ["IC.i", "VCE", "HB.Zload[0]"]
        result = self._check(
            _full_spec(expressions=["IC.i", "VCE", "mag(HB.Zload[0])"]),
            variables)
        self.assertTrue(result["ok"],
                        f"带点变量名不该被误报: {result['problems']}")
        self.assertEqual(result["problems"], [])

    def test_dotted_variable_still_caught_when_truly_missing(self):
        # 放宽不能放过真错：变量集合里没有 IC.ix 就必须报
        variables = list(self.VARIABLES) + ["IC.i"]
        result = self._check(_full_spec(expressions=["IC.ix"]), variables)
        self.assertFalse(result["ok"])
        self.assertIn("IC.ix", " ".join(str(p) for p in result["problems"]))

    def test_scalar_matches_its_indexed_dataset_form(self):
        # 表达式写标量名、数据集里是它的带下标版本时不该误报
        variables = list(self.VARIABLES) + ["Vout[2]"]
        result = self._check(_full_spec(expressions=["Vout"]), variables)
        self.assertTrue(result["ok"], f"Vout 应匹配 Vout[2]: {result['problems']}")

    def test_out_of_range_top_level_marker_is_a_problem(self):
        # 回归（2026-11-05）：工具形态的 markers（带 plot 下标）写在规格顶层时
        # 曾被静默丢弃 —— ok:true 却一个 marker 都没有。越界必须明说。
        spec = _full_spec(expressions=["dB(S(1,1))"])
        spec["markers"] = [{"plot": 7, "name": "m1", "type": "MAX"}]
        result = self._check(spec, self.VARIABLES)
        self.assertFalse(result["ok"])
        self.assertIn("plot=7", " ".join(str(p) for p in result["problems"]))

    def test_none_variables_skips_existence_check(self):
        # 契约 §1.4：variables=None 时跳过变量存在性检查
        result = self._check(_full_spec(expressions=["dB(S(3,1))"]), None)
        self.assertTrue(result["ok"])

    def test_flat_list_variables_are_accepted(self):
        # 契约 §1.4：variables 允许扁平列表
        result = self._check(_full_spec(expressions=["dB(S(2,1))"]),
                             ["freq", "S[1,1]", "S[2,1]"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["problems"], [])

    def test_independent_variable_freq_is_known(self):
        result = self._check(
            _full_spec(expressions=["freq"]),
            {"ivars": ["freq"], "dvars": []},
        )
        self.assertTrue(result["ok"], result["problems"])

    def test_smith_chart_accepts_complex_expression(self):
        # 契约 §1.3：smith/polar/list 吃复数，只有 rect/stacked 受限
        result = self._check(_full_spec(expressions=["S(1,1)"], kind="smith"),
                             self.VARIABLES)
        self.assertTrue(result["ok"], result["problems"])


# ---------------------------------------------------------------------------
# 规格级 markers（工具形态 {plot, trace, ...}）摊到各图
# ---------------------------------------------------------------------------
class TopLevelMarkersTest(unittest.TestCase):
    def _norm(self, markers, plots=None):
        spec = {"version": 1, "dataset": DATASET,
                "plots": plots or [{"kind": "rect", "expressions": ["dB(S(1,1))"]}],
                "markers": markers}
        return dd.normalize_spec(spec)

    def test_marker_goes_to_the_plot_it_names(self):
        norm = self._norm([{"plot": 0, "trace": 0, "name": "m1",
                            "indep_value": "1GHz", "type": "max"}])
        markers = norm["plots"][0]["markers"]
        self.assertEqual([m["name"] for m in markers], ["m1"])
        self.assertEqual(markers[0]["type"], "MAX")
        self.assertEqual(markers[0]["at"], "1GHz")
        self.assertEqual(markers[0]["trace"], 0)

    def test_at_wins_over_indep_value(self):
        norm = self._norm([{"plot": 0, "name": "m1", "at": "2GHz",
                            "indep_value": "9GHz"}])
        self.assertEqual(norm["plots"][0]["markers"][0]["at"], "2GHz")

    def test_absent_markers_leave_plot_untouched(self):
        spec = {"version": 1, "dataset": DATASET,
                "plots": [{"kind": "rect", "expressions": ["dB(S(1,1))"]}]}
        self.assertEqual(dd.normalize_spec(spec)["plots"][0]["markers"], [])

    def test_bad_type_still_rejected(self):
        with self.assertRaises(dd.SpecError):
            self._norm([{"plot": 0, "name": "m1", "type": "NOPE"}])

    def test_out_of_range_plot_is_recorded_not_dropped(self):
        norm = self._norm([{"plot": 4, "name": "m1"}],
                          [{"kind": "rect", "expressions": ["dB(S(1,1))"]}])
        self.assertEqual(norm["plots"][0]["_marker_overflow"], [4])


# ---------------------------------------------------------------------------
# 契约 §3.1 —— 必须导出的常量
# ---------------------------------------------------------------------------
class ContractConstantsTest(unittest.TestCase):
    def test_plot_kinds(self):
        self.assertEqual(tuple(dd.PLOT_KINDS), PLOT_KINDS)

    def test_real_only_kinds(self):
        self.assertEqual(tuple(dd.REAL_ONLY_KINDS), REAL_ONLY_KINDS)

    def test_real_wrappers(self):
        self.assertEqual(tuple(dd.REAL_WRAPPERS), REAL_WRAPPERS)

    def test_marker_types(self):
        self.assertEqual(tuple(dd.MARKER_TYPES), MARKER_TYPES)


# ---------------------------------------------------------------------------
# 契约 §7.5 / §0 铁律 1 —— 模块可 import，且不依赖 keysight
# ---------------------------------------------------------------------------
class ModuleImportTest(unittest.TestCase):
    def test_spec_error_is_a_value_error(self):
        self.assertTrue(issubclass(dd.SpecError, ValueError))

    def test_contract_symbols_are_exported(self):
        for name in ("SpecError", "dataset_var_to_expression", "is_real_valued",
                     "normalize_spec", "check_spec_feasible",
                     "render_display", "main"):
            with self.subTest(symbol=name):
                self.assertTrue(callable(getattr(dd, name)),
                                f"dds_display 必须导出可调用的 {name}")


if __name__ == "__main__":
    unittest.main()
