"""DDS 展示规格建议（dds_suggest）离线测试。

覆盖契约 §11 的四个函数：classify_variables / candidate_expressions /
recommend_skeleton / suggest_spec。全部离线可跑：不装 ADS、不 import keysight、
不 import Qt，模板注册表用合成 dict 或仓库内真实 dds_templates.json。

关键断言（契约 §1.3 / §7.4 / §11）：
  * suggest_spec 产出的 spec 必须能过 normalize_spec，且 check_spec_feasible 判可行；
  * rect / stacked 的表达式一律是实数量（复数会被 DDS 拒：Complex data is not
    supported on this plot type）；
  * 空变量 / 相对 dataset 等不可用输入必须 ok=False 且给中文 reason，不能抛异常。
"""

import ast
import json
import os
import re
import sys
import tempfile
import unittest
from contextlib import contextmanager

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(HERE)
for _path in (HERE, ROOT, os.path.join(ROOT, "addon", "ads_agent")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import dds_display as dd  # noqa: E402
import dds_suggest as sg  # noqa: E402

HERE_DIR = os.path.join(tempfile.gettempdir(), "dds_suggest_tests")
DATASET = os.path.join(HERE_DIR, "CG_from_S.ds")
REGISTRY_PATH = os.path.join(ROOT, "addon", "ads_agent", "dds_templates.json")

CONTRACT_KEYS = {"s_params", "y_params", "z_params", "dc", "time", "other"}
KINDS = ("rect", "smith", "polar", "list", "stacked")

#: 真实数据集变量清单（Lead 实测）：含非数值的端口名 PortName[*] 与端口阻抗
#: PortZ[*]，用来验证"非数值变量绝不进候选/规格"。
REAL_IVARS = ["freq"]
REAL_DVARS = ["S[1,1]", "S[1,2]", "S[2,1]", "S[2,2]",
              "Y[1,1]", "Y[1,2]", "Y[2,1]", "Y[2,2]",
              "PortZ[1]", "PortZ[2]", "PortName[1]", "PortName[2]"]
REAL_VARIABLES = {"ivars": list(REAL_IVARS), "dvars": list(REAL_DVARS)}
REAL_FLAT = REAL_IVARS + REAL_DVARS
NON_NUMERIC = ("PortName[1]", "PortName[2]")
BARE_PARAM_RE = re.compile(r"^(S|Y|Z)\(\d+,\d+\)$")
FORBIDDEN_IMPORTS = ("keysight", "pyqt5", "pyqt6", "pyside2", "pyside6")
HARDCODED_PATH_RE = re.compile(r"[A-Za-z]:[\\/]+ADS\b")


def _read(path):
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


def _names(variables):
    """把 dict/list/str 形式的变量集合摊平成名字列表（顺序保留）。"""
    if isinstance(variables, dict):
        names = list(variables.get("ivars") or []) + list(variables.get("dvars") or [])
    elif isinstance(variables, str):
        names = [variables]
    else:
        names = list(variables or [])
    return [str(name) for name in names]


def _sample_registry():
    """合成注册表：覆盖 insert_ok / 可解析比例 / 版式 / decorations 各种组合。"""
    return {
        "generated_at": "2026-11-05T00:00:00",
        "ads_build": "650",
        "python": "3.14",
        "datasets": [],
        "template_dir": "",
        "templates": {
            # 全通且有 smith + rect：应被选中
            "SP_GOOD.ddt": {
                "insert_ok": True,
                "plots": [
                    {"kind": "smith", "traces": ["S(1,1)"]},
                    {"kind": "rect", "traces": ["dB(S(2,1))"]},
                ],
                "decorations": 0,
                "traces": 4,
                "valid": 4,
                "invalid": 0,
                "notes": [],
                "error": "",
            },
            # 只有一半可解析：不该赢过 SP_GOOD
            "SP_HALF.ddt": {
                "insert_ok": True,
                "plots": [{"kind": "rect", "traces": ["Vout"]}],
                "decorations": 3,
                "traces": 4,
                "valid": 2,
                "invalid": 2,
                "notes": ["别的 testbench 变量名"],
                "error": "",
            },
            # 名字不是 SP_/S_Params_：即便全通也不参与 S 参数选型
            "Circles_Stability.ddt": {
                "insert_ok": True,
                "plots": [{"kind": "smith", "traces": ["S(1,1)"]}],
                "decorations": 1,
                "traces": 2,
                "valid": 2,
                "invalid": 0,
                "notes": [],
                "error": "",
            },
            # 插入即失败：必须被排除
            "SP_BROKEN.ddt": {
                "insert_ok": False,
                "plots": [{"kind": "smith", "traces": ["S(1,1)"]}],
                "decorations": 0,
                "traces": 4,
                "valid": 4,
                "invalid": 0,
                "notes": [],
                "error": "insert failed",
            },
            "GS_DC.ddt": {
                "insert_ok": True,
                "plots": [{"kind": "rect", "traces": ["Vout"]}],
                "decorations": 0,
                "traces": 2,
                "valid": 0,
                "invalid": 2,
                "notes": [],
                "error": "",
            },
        },
    }


@contextmanager
def _registry_env(path):
    """临时把注册表环境变量指到 path（None 表示删除）。"""
    saved = os.environ.get(sg.REGISTRY_ENV)
    if path is None:
        os.environ.pop(sg.REGISTRY_ENV, None)
    else:
        os.environ[sg.REGISTRY_ENV] = path
    try:
        yield
    finally:
        if saved is None:
            os.environ.pop(sg.REGISTRY_ENV, None)
        else:
            os.environ[sg.REGISTRY_ENV] = saved


# ---------------------------------------------------------------------------
# 模块卫生 —— 顶层只许标准库 + dds_display，不许 keysight / Qt / 盘符字面量
# ---------------------------------------------------------------------------
class ModuleHygieneTest(unittest.TestCase):
    def test_public_functions_exist(self):
        for name in ("classify_variables", "candidate_expressions",
                     "recommend_skeleton", "suggest_spec"):
            with self.subTest(name=name):
                self.assertTrue(callable(getattr(sg, name, None)), name)

    def test_top_level_imports_are_stdlib_or_dds_display(self):
        tree = ast.parse(_read(sg.__file__))
        stdlib = getattr(sys, "stdlib_module_names", None)
        for node in tree.body:                     # 只看顶层 import
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:                     # 相对导入
                    continue
                modules = [node.module or ""]
            else:
                continue
            for module in modules:
                with self.subTest(module=module):
                    self.assertTrue(module, "空的 import 目标")
                    if stdlib is not None:
                        self.assertIn(module.split(".")[0], stdlib)
                    self.assertNotIn(module.split(".")[0].lower(), FORBIDDEN_IMPORTS)
                    if module != "dds_display":
                        self.assertFalse(module.startswith("keysight"))
                        self.assertFalse(module.startswith("Py"))

    def test_no_keysight_or_qt_import_anywhere(self):
        tree = ast.parse(_read(sg.__file__))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = ([alias.name for alias in node.names]
                         if isinstance(node, ast.Import) else [node.module or ""])
                for name in names:
                    with self.subTest(name=name):
                        self.assertNotIn(name.split(".")[0].lower(), FORBIDDEN_IMPORTS)

    def test_no_hardcoded_machine_paths(self):
        for path in (sg.__file__, __file__):
            with self.subTest(path=os.path.basename(path)):
                self.assertIsNone(HARDCODED_PATH_RE.search(_read(path)),
                                  "不允许盘符字面量（发布包闸门）")


# ---------------------------------------------------------------------------
# 契约 §11.1 —— classify_variables
# ---------------------------------------------------------------------------
class ClassifyVariablesTest(unittest.TestCase):
    def _classify(self, variables):
        result = sg.classify_variables(variables)
        self.assertIsInstance(result, dict)
        self.assertEqual(set(result), CONTRACT_KEYS)
        for key in CONTRACT_KEYS:
            self.assertIsInstance(result[key], list)
        return result

    def test_empty_inputs(self):
        for variables in (None, [], {}, {"ivars": [], "dvars": []}, ""):
            with self.subTest(variables=variables):
                result = self._classify(variables)
                self.assertEqual(sum(len(result[key]) for key in CONTRACT_KEYS), 0)

    def test_s_parameters_and_independent_variable(self):
        result = self._classify({"ivars": ["freq"],
                                 "dvars": ["S[1,1]", "S[2,1]"]})
        self.assertEqual(result["s_params"], ["S[1,1]", "S[2,1]"])
        self.assertEqual(result["other"], ["freq"])
        self.assertEqual(result["y_params"], [])
        self.assertEqual(result["z_params"], [])

    def test_y_and_z_parameters(self):
        result = self._classify(["Y[1,1]", "Z[2,2]", "S(1,2)"])
        self.assertEqual(result["y_params"], ["Y[1,1]"])
        self.assertEqual(result["z_params"], ["Z[2,2]"])
        self.assertEqual(result["s_params"], ["S(1,2)"])

    def test_dc_heuristics(self):
        result = self._classify(["VCE", "Vout", "dc_offset", "V_DC", "ID.i"])
        self.assertIn("VCE", result["dc"])
        self.assertIn("dc_offset", result["dc"])
        self.assertIn("V_DC", result["dc"])
        self.assertIn("Vout", result["other"])

    def test_time_heuristics(self):
        result = self._classify(["time", "time1", "T", "S[1,1]"])
        self.assertIn("time", result["time"])
        self.assertIn("time1", result["time"])
        self.assertEqual(result["s_params"], ["S[1,1]"])

    def test_order_preserved_and_duplicates_dropped(self):
        result = self._classify(["S[1,1]", "S[1,1]", "freq", "S[2,1]"])
        self.assertEqual(result["s_params"], ["S[1,1]", "S[2,1]"])
        self.assertEqual(len(result["other"]), 1)

    def test_every_variable_lands_in_exactly_one_bucket(self):
        variables = ["freq", "S[1,1]", "Y[1,1]", "Z[1,1]", "VCE", "time", "mystery"]
        result = self._classify(variables)
        flat = [name for key in CONTRACT_KEYS for name in result[key]]
        self.assertEqual(sorted(flat), sorted(variables))

    def test_non_numeric_variables_go_to_other(self):
        # 真实数据集里的端口名是字符串，DDS 画不出曲线（契约 §11 + Lead 实测）
        result = self._classify(REAL_VARIABLES)
        self.assertIn("PortName[1]", result["other"])
        self.assertIn("PortName[2]", result["other"])
        for name in ("PortName[1]", "PortName[2]"):
            for key in ("s_params", "y_params", "z_params", "dc", "time"):
                self.assertNotIn(name, result[key])
        # PortZ 是实数量（端口阻抗），不是字符串，仍归 other 但可画
        self.assertIn("PortZ[1]", result["other"])


# ---------------------------------------------------------------------------
# 契约 §11.2 / §1.3 —— candidate_expressions
# ---------------------------------------------------------------------------
class CandidateExpressionsTest(unittest.TestCase):
    def test_empty_variables(self):
        for kind in KINDS:
            with self.subTest(kind=kind):
                self.assertEqual(sg.candidate_expressions([], kind), [])

    def test_rect_and_stacked_are_real_only(self):
        variables = ["S[1,1]", "S[2,1]", "Y[1,1]", "freq"]
        for kind in ("rect", "stacked"):
            candidates = sg.candidate_expressions(variables, kind)
            self.assertTrue(candidates, kind)
            for item in candidates:
                with self.subTest(kind=kind, expr=item["expr"]):
                    self.assertEqual(set(item), {"expr", "valid", "note"})
                    self.assertTrue(item["note"], "note 不能为空")
                    self.assertNotIn("[", item["expr"], "表达式必须是圆括号语法")
                    self.assertTrue(item["valid"])
                    self.assertTrue(dd.is_real_valued(item["expr"]),
                                    f"{kind} 只许实数量：{item['expr']}")
                    self.assertFalse(BARE_PARAM_RE.match(item["expr"]),
                                     f"{kind} 不许裸复数：{item['expr']}")

    def test_complex_kinds_offer_bare_complex(self):
        for kind in ("smith", "polar", "list"):
            candidates = sg.candidate_expressions(["S[1,1]"], kind)
            self.assertTrue(candidates, kind)
            exprs = [item["expr"] for item in candidates]
            self.assertIn("S(1,1)", exprs, f"{kind} 应给裸复数")
            bare = [item for item in candidates if item["expr"] == "S(1,1)"][0]
            self.assertTrue(bare["valid"])
            self.assertFalse(dd.is_real_valued(bare["expr"]))
            self.assertIn("complex", bare["note"].lower())

    def test_wrappers_are_all_offered_for_rect(self):
        exprs = [item["expr"]
                 for item in sg.candidate_expressions(["S[1,1]", "freq"], "rect")]
        for wrapper in sg.REAL_WRAPPER_ORDER:
            with self.subTest(wrapper=wrapper):
                self.assertIn(f"{wrapper}(S(1,1))", exprs)
        self.assertIn("freq", exprs, "独立变量本身也是实数量，可作为 rect 候选")

    def test_unknown_kind_returns_empty(self):
        for kind in ("pie", "", None):
            with self.subTest(kind=kind):
                self.assertEqual(sg.candidate_expressions(["S[1,1]"], kind), [])

    def test_kind_is_case_and_space_insensitive(self):
        # 宽松处理 "RECT" / " Rect "：与 "rect" 等价，方便直接传模板里的 kind
        expected = [item["expr"]
                    for item in sg.candidate_expressions(["S[1,1]"], "rect")]
        for kind in ("RECT", " Rect "):
            with self.subTest(kind=kind):
                self.assertEqual(
                    [item["expr"] for item in sg.candidate_expressions(["S[1,1]"], kind)],
                    expected)

    def test_dotted_variable_is_a_valid_candidate(self):
        # 早先这里断言"必须标 invalid"，那是 dds_display 把 IC.i 拆成
        # ["IC","i"] 的绕法。根因修掉之后（_BARE_IDENT_RE 吃点号），
        # DC 块的 IC.i 就该是一个合法可画的实数量变量 —— 真实模板
        # DC_BJT_T.ddt / BJT_curve_tracer.ddt 里逐字写的就是 IC.i。
        candidates = sg.candidate_expressions(["IC.i"], "rect")
        self.assertTrue(candidates)
        for item in candidates:
            with self.subTest(expr=item["expr"]):
                self.assertTrue(item["valid"], "IC.i 是合法变量名，不该被标 invalid")
        self.assertIn("IC.i", [item["expr"] for item in candidates])

    def test_no_duplicate_expressions(self):
        candidates = sg.candidate_expressions(["freq", "freq", "S[1,1]"], "rect")
        exprs = [item["expr"] for item in candidates]
        self.assertEqual(len(exprs), len(set(exprs)))

    def test_candidate_count_is_capped(self):
        variables = ["S[%d,%d]" % (i, j) for i in range(1, 5) for j in range(1, 5)]
        candidates = sg.candidate_expressions(variables, "rect")
        self.assertLessEqual(len(candidates), sg.CANDIDATE_LIMIT)
        self.assertEqual(len(candidates), sg.CANDIDATE_LIMIT)

    def test_non_numeric_variables_are_never_offered(self):
        # PortName[1] 是字符串：选进图里必然 invalid，必须彻底跳过
        for kind in KINDS:
            candidates = sg.candidate_expressions(REAL_FLAT, kind)
            self.assertTrue(candidates, kind)
            for item in candidates:
                with self.subTest(kind=kind, expr=item["expr"]):
                    self.assertNotIn("PortName", item["expr"])
                    for name in NON_NUMERIC:
                        self.assertNotIn(name, dd.expression_variable_refs(item["expr"]))

    def test_non_numeric_only_dataset_yields_no_candidates(self):
        for kind in KINDS:
            with self.subTest(kind=kind):
                self.assertEqual(
                    sg.candidate_expressions(["PortName[1]", "PortName[2]"], kind), [])


# ---------------------------------------------------------------------------
# 契约 §11.3 / §5 —— recommend_skeleton
# ---------------------------------------------------------------------------
class RecommendSkeletonTest(unittest.TestCase):
    def _recommend(self, classified, registry):
        result = sg.recommend_skeleton(classified, registry=registry)
        self.assertIsInstance(result, dict)
        for key in ("kind", "template", "reason"):
            self.assertIn(key, result)
        self.assertIn(result["kind"], ("template", "blank"))
        self.assertIsInstance(result["template"], str)
        self.assertTrue(result["reason"], "reason 不能为空")
        return result

    def test_no_variables_is_blank(self):
        for classified in (None, {}, [], {"other": []}):
            with self.subTest(classified=classified):
                result = self._recommend(classified, _sample_registry())
                self.assertEqual(result["kind"], "blank")
                self.assertEqual(result["template"], "")

    def test_s_params_prefer_insert_ok_and_high_ratio(self):
        result = self._recommend({"s_params": ["S[1,1]", "S[2,1]"]},
                                 _sample_registry())
        self.assertEqual(result["kind"], "template")
        self.assertEqual(result["template"], "SP_GOOD.ddt")
        self.assertIn("SP_GOOD.ddt", result["reason"])

    def test_s_params_ignore_non_s_param_template_names(self):
        registry = _sample_registry()
        # 把 Circles_Stability 加到 100% 全通也不该抢走 S 参数的选型
        registry["templates"]["Circles_Stability.ddt"]["traces"] = 8
        registry["templates"]["Circles_Stability.ddt"]["valid"] = 8
        result = self._recommend({"s_params": ["S[1,1]"]}, registry)
        self.assertEqual(result["template"], "SP_GOOD.ddt")

    def test_s_params_exclude_broken_templates(self):
        registry = {"templates": {"SP_BROKEN.ddt": {
            "insert_ok": False, "traces": 4, "valid": 4,
            "plots": [{"kind": "smith", "traces": ["S(1,1)"]}]}}}
        result = self._recommend({"s_params": ["S[1,1]"]}, registry)
        self.assertEqual(result["kind"], "blank")
        self.assertEqual(result["template"], "")

    def test_s_params_without_registry_is_blank_with_reason(self):
        for registry in ({}, {"templates": {}}):
            with self.subTest(registry=registry):
                result = self._recommend({"s_params": ["S[1,1]"]}, registry)
                self.assertEqual(result["kind"], "blank")
                self.assertIn("模板", result["reason"])
        # registry=None 时读环境变量指定的注册表；路径不存在也必须优雅退回 blank
        missing = os.path.join(HERE_DIR, "no_such_registry_for_recommend.json")
        with _registry_env(missing):
            result = sg.recommend_skeleton({"s_params": ["S[1,1]"]})
        self.assertEqual(result["kind"], "blank")
        self.assertEqual(result["template"], "")

    def test_dc_prefers_gs_dc(self):
        result = self._recommend({"dc": ["VCE"]}, _sample_registry())
        self.assertEqual(result["kind"], "template")
        self.assertEqual(result["template"], sg.DC_TEMPLATE)

    def test_dc_without_gs_dc_falls_back_to_blank(self):
        registry = {"templates": {"SP_GOOD.ddt": {
            "insert_ok": True, "traces": 4, "valid": 4,
            "plots": [{"kind": "smith", "traces": ["S(1,1)"]}]}}}
        result = self._recommend({"dc": ["VCE"]}, registry)
        self.assertEqual(result["kind"], "blank")

    def test_tie_breaks_favour_nwa_then_shorter_name(self):
        registry = {"templates": {
            "SP_DiffT.ddt": {"insert_ok": True, "traces": 4, "valid": 4,
                             "plots": [{"kind": "rect", "traces": ["dB(S(2,1))"]}]},
            "SP_NWA_T.ddt": {"insert_ok": True, "traces": 4, "valid": 4,
                             "plots": [{"kind": "smith", "traces": ["S(1,1)"]}]},
        }}
        result = self._recommend({"s_params": ["S[1,1]"]}, registry)
        self.assertEqual(result["template"], "SP_NWA_T.ddt")

    def test_raw_variable_list_is_tolerated(self):
        result = sg.recommend_skeleton(["S[1,1]"], registry=_sample_registry())
        self.assertEqual(result["template"], "SP_GOOD.ddt")

    @unittest.skipUnless(os.path.isfile(REGISTRY_PATH), "本机没有模板注册表")
    def test_real_registry_picks_feasible_s_param_template(self):
        registry = json.loads(_read(REGISTRY_PATH))
        result = self._recommend(
            {"s_params": ["S[1,1]", "S[2,1]", "S[1,2]", "S[2,2]"]}, registry)
        self.assertEqual(result["kind"], "template", result["reason"])
        name = result["template"]
        self.assertTrue(name.upper().startswith(("SP_", "S_PARAMS")), name)
        entry = registry["templates"][name]
        self.assertTrue(entry["insert_ok"])
        self.assertGreater(entry.get("valid", 0), 0, "选中的模板必须至少有一条可解析")


# ---------------------------------------------------------------------------
# 契约 §11.4 / §1.1 / §1.4 —— suggest_spec
# ---------------------------------------------------------------------------
class SuggestSpecTest(unittest.TestCase):
    def _suggest(self, variables, **kwargs):
        return sg.suggest_spec(DATASET, variables, **kwargs)

    def _assert_ok_spec(self, result, variables):
        self.assertIsInstance(result, dict)
        for key in ("ok", "spec", "notes", "warnings", "reason"):
            self.assertIn(key, result)
        self.assertIsInstance(result["notes"], list)
        self.assertIsInstance(result["warnings"], list)
        self.assertTrue(result["ok"], f"期望 ok=True：{result['reason']}")
        spec = result["spec"]
        self.assertIsInstance(spec, dict)

        normalized = dd.normalize_spec(spec)          # 不能抛 SpecError
        verdict = dd.check_spec_feasible(spec, variables)
        self.assertTrue(verdict["ok"],
                        f"spec 不可行：{verdict['problems']}")
        self.assertLessEqual(len(normalized["plots"]), sg.MAX_PLOTS_LIMIT)
        for plot in normalized["plots"]:
            with self.subTest(kind=plot["kind"]):
                self.assertIn(plot["kind"], dd.PLOT_KINDS)
                self.assertTrue(plot["expressions"])
                for expr in plot["expressions"]:
                    self.assertNotIn("[", expr)
                    if plot["kind"] in dd.REAL_ONLY_KINDS:
                        self.assertTrue(dd.is_real_valued(expr),
                                        f"{plot['kind']} 只许实数量：{expr}")
                for expr in plot["expressions"]:
                    for name in dd.expression_variable_refs(expr):
                        self.assertIn(name, _names(variables),
                                      "表达式引用的变量必须来自数据集")
        return spec

    def test_empty_variables_returns_reason_not_exception(self):
        for variables in ([], {}, None, {"ivars": [], "dvars": []}):
            with self.subTest(variables=variables):
                result = self._suggest(variables)
                self.assertFalse(result["ok"])
                self.assertIsNone(result["spec"])
                self.assertTrue(result["reason"], "失败必须给 reason")
                self.assertRegex(result["reason"], r"[\u4e00-\u9fff]",
                                 "reason 用中文")

    def test_dataset_must_be_absolute(self):
        for dataset in ("", "rel/path.ds", None):
            with self.subTest(dataset=dataset):
                result = sg.suggest_spec(dataset, ["S[1,1]"])
                self.assertFalse(result["ok"])
                self.assertIsNone(result["spec"])
                self.assertIn("dataset", result["reason"])

    def test_two_port_s_parameters(self):
        result = self._suggest(["freq", "S[1,1]", "S[2,1]", "S[1,2]", "S[2,2]"])
        spec = self._assert_ok_spec(result, ["freq", "S[1,1]", "S[2,1]",
                                             "S[1,2]", "S[2,2]"])
        self.assertTrue(result["notes"], "notes 应说明选型与图数")
        self.assertFalse(any("跳过" in note for note in result["warnings"]),
                         "没有变量该被跳过")
        kinds = [plot["kind"] for plot in spec["plots"]]
        self.assertIn("smith", kinds)
        self.assertIn("rect", kinds)

    def test_rect_plots_never_contain_complex_expressions(self):
        result = self._suggest(["S[1,1]", "S[2,1]", "S[1,2]", "S[2,2]"])
        self._assert_ok_spec(result, ["S[1,1]", "S[2,1]", "S[1,2]", "S[2,2]"])
        for plot in result["spec"]["plots"]:
            if plot["kind"] in dd.REAL_ONLY_KINDS:
                for expr in plot["expressions"]:
                    self.assertTrue(dd.is_real_valued(expr))

    def test_mixed_variables_feasible(self):
        variables = ["freq", "S[1,1]", "S[2,1]", "Z[1,1]", "Y[2,1]",
                     "VCE", "time1", "unknown_thing"]
        result = self._suggest(variables, max_plots=8)
        self._assert_ok_spec(result, variables)

    def test_dc_only_uses_gs_dc_when_available(self):
        registry = _sample_registry()
        result = self._suggest(["VCE", "VBE"], registry=registry)
        spec = self._assert_ok_spec(result, ["VCE", "VBE"])
        self.assertEqual(spec["skeleton"]["kind"], "template")
        self.assertEqual(spec["skeleton"]["template"], sg.DC_TEMPLATE)
        self.assertTrue(any("直流" in note for note in result["warnings"]))

    def test_unknown_variable_is_drawn_as_real(self):
        result = self._suggest(["mystery_var"])
        spec = self._assert_ok_spec(result, ["mystery_var"])
        self.assertEqual(spec["plots"][0]["kind"], "rect")
        self.assertEqual(spec["plots"][0]["expressions"], ["mystery_var"])

    def test_dotted_variable_is_kept_not_skipped(self):
        # 与上一条同源：IC.i 曾经被"无法原样反推"的理由跳过并写 warning。
        # 根因修掉后它必须被正常画出来，否则 DC 数据集永远只能得到空白规格。
        result = self._suggest(["IC.i", "S[1,1]"])
        spec = self._assert_ok_spec(result, ["IC.i", "S[1,1]"])
        flat = [expr for plot in spec["plots"] for expr in plot["expressions"]]
        self.assertIn("IC.i", flat, "IC.i 是合法变量，应当被画进规格")
        self.assertFalse([note for note in result["warnings"] if "IC.i" in note],
                         "IC.i 不该再出现在跳过警告里")

    def test_max_plots_default_is_four(self):
        variables = ["S[%d,%d]" % (i, i) for i in range(1, 5)]
        result = self._suggest(variables)
        spec = self._assert_ok_spec(result, variables)
        self.assertLessEqual(len(spec["plots"]), sg.DEFAULT_MAX_PLOTS)

    def test_max_plots_is_clamped(self):
        variables = ["S[%d,%d]" % (i, i) for i in range(1, 7)]
        result = self._suggest(variables, max_plots=99)
        spec = self._assert_ok_spec(result, variables)
        self.assertLessEqual(len(spec["plots"]), sg.MAX_PLOTS_LIMIT)
        for bad in (0, -3, "x", None):
            with self.subTest(max_plots=bad):
                result = self._suggest(variables, max_plots=bad)
                spec = self._assert_ok_spec(result, variables)
                self.assertLessEqual(len(spec["plots"]), sg.DEFAULT_MAX_PLOTS)

    def test_missing_registry_degrades_to_blank_but_spec_is_usable(self):
        missing = os.path.join(HERE_DIR, "no_such_registry.json")
        with _registry_env(missing):
            result = self._suggest(["S[1,1]", "S[2,1]"])
        spec = self._assert_ok_spec(result, ["S[1,1]", "S[2,1]"])
        self.assertEqual(spec["skeleton"]["kind"], "blank")
        self.assertTrue(any("模板" in note for note in result["notes"]))

    def test_corrupt_registry_degrades_to_blank(self):
        os.makedirs(HERE_DIR, exist_ok=True)
        corrupt = os.path.join(HERE_DIR, "corrupt_registry.json")
        with open(corrupt, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        with _registry_env(corrupt):
            result = self._suggest(["S[1,1]", "S[2,1]"])
        spec = self._assert_ok_spec(result, ["S[1,1]", "S[2,1]"])
        self.assertEqual(spec["skeleton"]["kind"], "blank")

    def test_registry_env_override_is_used(self):
        os.makedirs(HERE_DIR, exist_ok=True)
        path = os.path.join(HERE_DIR, "custom_registry.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"templates": {"SP_CUSTOM.ddt": {
                "insert_ok": True, "traces": 4, "valid": 4,
                "plots": [{"kind": "smith", "traces": ["S(1,1)"]}]}}},
                handle, ensure_ascii=False)
        with _registry_env(path):
            result = self._suggest(["S[1,1]", "S[2,1]"])
        spec = self._assert_ok_spec(result, ["S[1,1]", "S[2,1]"])
        self.assertEqual(spec["skeleton"]["template"], "SP_CUSTOM.ddt")

    def test_output_name_and_dataset_are_filled(self):
        result = self._suggest(["S[1,1]", "S[2,1]"])
        spec = self._assert_ok_spec(result, ["S[1,1]", "S[2,1]"])
        self.assertEqual(spec["dataset"], DATASET)
        self.assertTrue(spec["output"]["name"].endswith("_display"))

    def test_dict_variables_form_matches_list_form(self):
        variables = {"ivars": ["freq"], "dvars": ["S[1,1]", "S[2,1]"]}
        as_dict = self._suggest(variables)
        as_list = self._suggest(["freq", "S[1,1]", "S[2,1]"])
        self._assert_ok_spec(as_dict, variables)
        self._assert_ok_spec(as_list, ["freq", "S[1,1]", "S[2,1]"])
        self.assertEqual(len(as_dict["spec"]["plots"]),
                         len(as_list["spec"]["plots"]))

    def test_non_numeric_variables_excluded_from_spec(self):
        # 真实变量清单：PortName[1]/[2] 不能出现在任何图里，且要给出跳过说明
        result = self._suggest(REAL_VARIABLES, max_plots=8)
        spec = self._assert_ok_spec(result, REAL_VARIABLES)
        flat = [expr for plot in spec["plots"] for expr in plot["expressions"]]
        for expr in flat:
            self.assertNotIn("PortName", expr)
        self.assertTrue(any("非数值" in warning for warning in result["warnings"]),
                        f"应说明跳过了非数值变量：{result['warnings']}")
        # PortZ[1] 是实数量，应被画出来（real() 包裹后仍引用同一个变量）
        self.assertTrue(any("PortZ" in expr for expr in flat),
                        f"PortZ 应画成矩形图：{flat}")

    @unittest.skipUnless(os.path.isfile(REGISTRY_PATH), "本机没有模板注册表")
    def test_real_registry_spec_is_feasible(self):
        variables = ["freq", "S[1,1]", "S[2,1]", "S[1,2]", "S[2,2]"]
        result = self._suggest(variables)
        spec = self._assert_ok_spec(result, variables)
        self.assertEqual(spec["skeleton"]["kind"], "template")


if __name__ == "__main__":
    unittest.main(verbosity=2)
