"""``dds_runner.list_variables()`` 离线测试（契约 §10）。

契约（唯一事实来源）：
``docs/specs/数据展示窗口生成接口契约.md`` 文末「第二轮（P1/P2）契约增补」
的 §10 —— 仍然走"ADS python.exe 子进程 + 结果写文件"的既有通道。

**离线即可全绿**：不需要 ADS、不需要 keysight、不需要 HPEESOF_DIR。
子进程用 ``mock`` 隔离；内嵌脚本本身则用**假 keysight 包**在本地解释器里真跑一遍，
这样"脚本里的 API 用法写错"也能被抓到，而不是只测父进程的 JSON 解析。

运行::

    python -X utf8 -m pytest tests/test_dds_vars.py -q
    python -X utf8 tests/test_dds_vars.py
"""

import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(HERE)
for _path in (HERE, ROOT, os.path.join(ROOT, "addon", "ads_agent")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

# 契约 §0 铁律 1：dds_runner 顶层只允许标准库；这行 import 即验证。
import dds_runner as dr  # noqa: E402


#: 契约 §10 的返回键（一个不多、一个不少）
VARS_KEYS = {"ok", "variables", "ivars", "dvars", "reason"}

#: 假安装（不是本机路径：换台机器也一样跑）
FAKE_ROOT = os.path.join(ROOT, "fake", "ADS2027")
FAKE_INSTALL = {
    "root": FAKE_ROOT,
    "python": os.path.join(FAKE_ROOT, "tools", "python", "python.exe"),
    "packages": os.path.join(FAKE_ROOT, "tools", "python", "packages"),
}

VALID_VARS = {
    "ok": True,
    "ivars": ["freq"],
    "dvars": ["S[1,1]", "S[2,1]"],
    "reason": "",
}

#: 发布包闸门 ``tests/test_packaging.py::test_no_hardcoded_machine_paths``
#: 用的正则（tools/build_release.py 的 HARDCODED_PATTERNS 第一条）。
DRIVE_LETTER_ADS = re.compile(r"[A-Za-z]:[\\/]+ADS\b", re.IGNORECASE)

#: ``_run(dataset=...)`` 的"没传"标记（``None`` 本身是一个有效用例）
_UNSET = object()

#: 假 keysight 包：模拟真实 ``keysight.ads.dataset`` 的公开形状
#: （``dataset.varblocks`` 是 名字→VariableBlock 的映射，块上有 .ivars/.dvars，
#: 变量对象有 .name，真实 repr 是 ``<Variable "freq">``）。
_KEYSIGHT_STUB = '''# -*- coding: utf-8 -*-
"""测试替身：模拟 keysight.ads.dataset（离线，不依赖真实 ADS）。"""
import os

MODE = os.environ.get("ADS_VARS_STUB_MODE", "varblocks")


class Variable:
    def __init__(self, name):
        self.name = name

    def __repr__(self):
        return '<Variable "%s">' % self.name

    def __str__(self):
        return self.__repr__()


class ReprOnly:
    """没有 .name，只能从 repr 里剥出来。"""

    def __init__(self, name):
        self._name = name

    def __repr__(self):
        return '<Variable "%s">' % self._name

    def __str__(self):
        return self.__repr__()


class Block:
    def __init__(self, name, ivars, dvars):
        self.name = name
        self.ivars = ivars
        self.dvars = dvars


class ExplodingBlock:
    name = "BOOM"

    @property
    def ivars(self):
        raise RuntimeError("模拟：变量块损坏")

    @property
    def dvars(self):
        raise RuntimeError("模拟：变量块损坏")


class Dataset:
    def __init__(self, blocks):
        self.varblocks = {b.name: b for b in blocks}

    def values(self):
        return list(self.varblocks.values())


class ValuesOnlyDataset:
    def __init__(self, blocks):
        self._blocks = blocks

    def values(self):
        return list(self._blocks)


def open(path):
    if not os.path.isfile(path):
        raise FileNotFoundError("模拟：数据集不存在 %s" % path)
    normal = Block("SP1.SP", [Variable("freq")],
                   [Variable("S[1,1]"), Variable("S[2,1]"), ReprOnly("Vb")])
    if MODE == "values":
        return ValuesOnlyDataset([normal])
    if MODE == "blockerror":
        return Dataset([ExplodingBlock(), normal])
    if MODE == "allblockserror":
        return Dataset([ExplodingBlock()])
    return Dataset([normal])
'''

#: 假 keysight 包：一导入就失败（模拟"这台机器没装 keysight"）。
_KEYSIGHT_IMPORT_FAIL_STUB = '''# -*- coding: utf-8 -*-
raise ImportError("模拟：此环境没有 keysight 数据集接口")
'''


def _write_file(path, body):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(body)
    return path


def _write_package(root, rel_path, body):
    return _write_file(os.path.join(root, *rel_path.split("/")), body)


def _first_real_dataset(root):
    """仓库里第一个真实 ``.ds``（没有就返回 None，让测试跳过）。"""
    base = os.path.join(root, "output", "datasheet")
    if not os.path.isdir(base):
        return None
    found = []
    for dirpath, _dirnames, filenames in os.walk(base):
        for name in filenames:
            if name.lower().endswith(".ds"):
                found.append(os.path.join(dirpath, name))
    found.sort()
    return found[0] if found else None


def _assert_contract_shape(case, result):
    """契约 §10：返回必须是这五个键，且类型正确。"""
    case.assertIsInstance(result, dict)
    case.assertEqual(set(result), VARS_KEYS)
    case.assertIsInstance(result["ok"], bool)
    for key in ("variables", "ivars", "dvars"):
        case.assertIsInstance(result[key], list)
        for name in result[key]:
            case.assertIsInstance(name, str)
            case.assertTrue(name.strip(), "%s 里不能有空名字" % key)
    case.assertIsInstance(result["reason"], str)


# ---------------------------------------------------------------------------
# 父进程侧：成功路径（mock 子进程）
# ---------------------------------------------------------------------------
class _VarsCase(unittest.TestCase):
    """共用夹具：一个真实的 .ds 占位文件 + 临时目录残留检查。"""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ads_dds_vars_case_")
        cls.dataset = os.path.join(cls.tmpdir, "CG_from_S.ds")
        with open(cls.dataset, "wb") as handle:
            handle.write(b"fake dataset")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def setUp(self):
        self._before = self._leftovers()

    def tearDown(self):
        for path in self._leftovers() - self._before:
            shutil.rmtree(path, ignore_errors=True)

    @staticmethod
    def _leftovers():
        """临时目录里本模块前缀的残留目录（成功路径必须一个都不留）。"""
        root = tempfile.gettempdir()
        try:
            names = os.listdir(root)
        except OSError:
            return set()
        return {os.path.join(root, name) for name in names
                if name.startswith("ads_dds_vars_")}

    def _fake_child(self, payload=None, text=None, produce=True, error=None):
        """构造 ``_run_child`` 替身：把 payload 写进 cmd 里的结果文件。"""
        calls = {"cmd": [], "env": [], "script": [], "script_exists": []}

        def _fake(cmd, env, timeout, cancel_event):
            cmd = list(cmd)
            calls["cmd"].append(cmd)
            calls["env"].append(dict(env))
            calls["timeout"] = timeout
            calls["cancel_event"] = cancel_event
            if len(cmd) > 1:
                calls["script_exists"].append(os.path.isfile(cmd[1]))
                try:
                    with open(cmd[1], "r", encoding="utf-8") as handle:
                        calls["script"].append(handle.read())
                except OSError:
                    calls["script"].append("")
            if error is not None:
                raise error
            if produce:
                result_path = cmd[-1]
                with open(result_path, "w", encoding="utf-8") as handle:
                    if text is not None:
                        handle.write(text)
                    else:
                        json.dump(payload if payload is not None
                                  else dict(VALID_VARS),
                                  handle, ensure_ascii=False)
            return subprocess.CompletedProcess(args=cmd, returncode=0,
                                               stdout="", stderr=""), None

        return _fake, calls

    def _run(self, fake, install=FAKE_INSTALL, dataset=_UNSET, **kwargs):
        target = self.dataset if dataset is _UNSET else dataset
        with mock.patch.object(dr, "find_ads_install", return_value=install), \
                mock.patch.object(dr, "_run_child", side_effect=fake):
            return dr.list_variables(target, **kwargs)

    def _failed(self, result, *fragments):
        _assert_contract_shape(self, result)
        self.assertFalse(result["ok"], "这个场景必须失败")
        self.assertTrue(result["reason"].strip(), "失败必须有非空中文 reason")
        for fragment in fragments:
            self.assertIn(fragment, result["reason"])
        self.assertEqual(result["variables"], [])
        self.assertEqual(result["ivars"], [])
        self.assertEqual(result["dvars"], [])
        return result


class SuccessTest(_VarsCase):
    def test_returns_contract_shape_and_union(self):
        fake, calls = self._fake_child()
        result = self._run(fake)
        _assert_contract_shape(self, result)
        self.assertTrue(result["ok"])
        self.assertEqual(result["reason"], "")
        # variables = ivars + dvars（保序、去重）
        self.assertEqual(result["variables"],
                         ["freq", "S[1,1]", "S[2,1]"])
        self.assertEqual(result["ivars"], ["freq"])
        self.assertEqual(result["dvars"], ["S[1,1]", "S[2,1]"])

    def test_union_dedupes_and_keeps_first_seen_order(self):
        payload = {"ok": True, "ivars": ["freq", "Vb", "freq"],
                   "dvars": ["freq", "S[1,1]", "Vb"], "reason": ""}
        fake, _calls = self._fake_child(payload=payload)
        result = self._run(fake)
        self.assertTrue(result["ok"])
        self.assertEqual(result["ivars"], ["freq", "Vb"])
        self.assertEqual(result["dvars"], ["freq", "S[1,1]", "Vb"])
        self.assertEqual(result["variables"], ["freq", "Vb", "S[1,1]"])

    def test_uses_ads_interpreter_script_and_result_file(self):
        fake, calls = self._fake_child()
        self._run(fake)
        cmd = calls["cmd"][0]
        self.assertEqual(cmd[0], FAKE_INSTALL["python"], "必须用 ADS 自带解释器")
        self.assertTrue(calls["script_exists"][0],
                        "内嵌脚本必须先落到临时目录再执行")
        self.assertEqual(cmd[2], os.path.abspath(self.dataset))
        self.assertTrue(cmd[3].endswith("variables.json"))
        self.assertIsNone(calls["cancel_event"], "list_variables 没有 cancel 参数")

    def test_env_comes_from_build_env(self):
        fake, calls = self._fake_child()
        self._run(fake)
        env = calls["env"][0]
        self.assertEqual(env.get("HPEESOF_DIR"), FAKE_INSTALL["root"])
        self.assertIn(FAKE_INSTALL["packages"],
                      env.get("PYTHONPATH", "").split(os.pathsep))

    def test_embedded_script_uses_dataset_api_and_never_keysight_at_top(self):
        fake, calls = self._fake_child()
        self._run(fake)
        script = calls["script"][0]
        self.assertIn("keysight.ads.dataset", script)
        self.assertIn("varblocks", script)
        # 顶层只许标准库：keysight 必须写在函数体里（缩进后）
        for line in script.splitlines():
            if "import keysight" in line:
                self.assertTrue(line.startswith((" ", "\t")),
                                "keysight 不能在脚本顶层 import：%r" % line)

    def test_dirty_payload_is_coerced_into_clean_name_lists(self):
        payload = {"ok": True,
                   "ivars": [" freq ", "", None, "freq"],
                   "dvars": ["S[1,1]", 3, "  "],
                   "reason": ""}
        fake, _calls = self._fake_child(payload=payload)
        result = self._run(fake)
        self.assertTrue(result["ok"])
        self.assertEqual(result["ivars"], ["freq"])
        self.assertEqual(result["dvars"], ["S[1,1]", "3"])
        self.assertEqual(result["variables"], ["freq", "S[1,1]", "3"])

    def test_missing_variable_lists_are_treated_as_empty(self):
        fake, _calls = self._fake_child(payload={"ok": True, "reason": ""})
        result = self._run(fake)
        self.assertTrue(result["ok"])
        self.assertEqual(result["variables"], [])

    def test_success_leaves_no_temp_directory(self):
        fake, _calls = self._fake_child()
        result = self._run(fake)
        self.assertTrue(result["ok"])
        self.assertEqual(self._leftovers() - self._before, set())

    def test_relative_dataset_is_absolutized(self):
        fake, calls = self._fake_child()
        # 用仓库里的真实文件当"数据集"：本用例只验证相对路径 → 绝对路径，
        # 而 list_variables 只要求路径存在（扩展名由调用方负责）。
        rel = os.path.join("addon", "ads_agent", "dds_runner.py")
        self.assertTrue(os.path.isfile(rel))
        result = self._run(fake, dataset=rel)
        self.assertTrue(result["ok"])
        self.assertEqual(calls["cmd"][0][2], os.path.abspath(rel))


# ---------------------------------------------------------------------------
# 父进程侧：一切故障都是 ok=False + 中文 reason
# ---------------------------------------------------------------------------
class FailureTest(_VarsCase):
    def test_missing_result_file(self):
        fake, _calls = self._fake_child(produce=False)
        self._failed(self._run(fake), "读取数据集变量失败")

    def test_unparseable_result_file(self):
        fake, _calls = self._fake_child(text="这不是 JSON")
        self._failed(self._run(fake), "读取数据集变量失败", "variables.json")

    def test_result_file_is_not_a_json_object(self):
        fake, _calls = self._fake_child(text='["freq", "S[1,1]"]')
        self._failed(self._run(fake), "读取数据集变量失败")

    def test_child_reports_failure_reason_is_passed_through(self):
        payload = {"ok": False, "reason": "数据集打不开：文件被 ADS 占用"}
        fake, _calls = self._fake_child(payload=payload)
        result = self._failed(self._run(fake))
        self.assertIn("数据集打不开", result["reason"])

    def test_child_failure_without_reason_gets_chinese_fallback(self):
        for payload in ({"ok": False, "reason": ""}, {"ok": False}):
            with self.subTest(payload=payload):
                fake, _calls = self._fake_child(payload=payload)
                result = self._failed(self._run(fake))
                self.assertIn("数据集", result["reason"])

    def test_timeout(self):
        fake, _calls = self._fake_child(
            error=subprocess.TimeoutExpired(cmd="fake", timeout=1))
        self._failed(self._run(fake, timeout_s=1), "超时")

    def test_missing_interpreter(self):
        fake, _calls = self._fake_child(
            error=FileNotFoundError("模拟：解释器不见了"))
        self._failed(self._run(fake), "无法启动 ADS 解释器")

    def test_os_error(self):
        fake, _calls = self._fake_child(error=OSError(13, "模拟：拒绝访问"))
        self._failed(self._run(fake), "启动 ADS 子进程失败")

    def test_subprocess_error(self):
        fake, _calls = self._fake_child(
            error=subprocess.SubprocessError("模拟：子进程炸了"))
        self._failed(self._run(fake), "ADS 子进程异常退出")

    def test_unexpected_error_is_swallowed(self):
        fake, _calls = self._fake_child(error=RuntimeError("模拟：意料之外"))
        self._failed(self._run(fake), "意外")

    def test_timeout_none_is_allowed(self):
        fake, _calls = self._fake_child()
        result = self._run(fake, timeout_s=None)
        self.assertTrue(result["ok"])


# ---------------------------------------------------------------------------
# 父进程侧：参数与安装探测（契约 §10：找不到 ADS 不留临时目录）
# ---------------------------------------------------------------------------
class MissingInstallAndDatasetTest(_VarsCase):
    def test_missing_install_reports_chinese_reason_and_leaves_nothing(self):
        fake, calls = self._fake_child()
        result = self._run(fake, install=None)
        self._failed(result, "未找到 ADS 安装")
        self.assertEqual(calls["cmd"], [], "没装 ADS 时不该起子进程")
        self.assertEqual(self._leftovers() - self._before, set(),
                         "找不到 ADS 时不许留下临时目录")

    def test_empty_dataset_argument(self):
        fake, calls = self._fake_child()
        for value in ("", "   ", None, '"   "'):
            with self.subTest(value=value):
                result = self._run(fake, dataset=value)
                self._failed(result)
        self.assertEqual(calls["cmd"], [], "数据集参数为空时不该起子进程")
        self.assertEqual(self._leftovers() - self._before, set())

    def test_nonexistent_dataset(self):
        fake, calls = self._fake_child()
        missing = os.path.join(self.tmpdir, "nope.ds")
        result = self._run(fake, dataset=missing)
        self._failed(result, "数据集不存在", missing)
        self.assertEqual(calls["cmd"], [], "数据集不存在时不该起子进程")
        self.assertEqual(self._leftovers() - self._before, set())

    def test_failure_reason_mentions_kept_temp_dir(self):
        fake, _calls = self._fake_child(produce=False)
        result = self._run(fake)
        self._failed(result, "临时目录已保留")
        kept = result["reason"].split("临时目录已保留：", 1)[1].rstrip("）)")
        self.assertTrue(os.path.isdir(kept), "reason 里给的目录必须真的存在")

    def test_keysight_is_never_imported_in_process(self):
        fake, _calls = self._fake_child()
        with mock.patch.dict(sys.modules, {"keysight": None}):
            result = self._run(fake)
        self.assertTrue(result["ok"],
                        "父进程不该 import keysight，阻断后仍必须能工作")


# ---------------------------------------------------------------------------
# 内嵌脚本：用假 keysight 包在本地解释器里真跑（离线）
# ---------------------------------------------------------------------------
class EmbeddedScriptTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ads_dds_vars_script_")
        cls.script = _write_file(os.path.join(cls.tmpdir, "list_vars.py"),
                                 dr._VARS_CHILD_SCRIPT)
        cls.dataset = os.path.join(cls.tmpdir, "CG_from_S.ds")
        with open(cls.dataset, "wb") as handle:
            handle.write(b"fake dataset")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def _run_script(self, stub_body, mode="varblocks", dataset=None):
        stub_root = tempfile.mkdtemp(prefix="stub_", dir=self.tmpdir)
        _write_package(stub_root, "keysight/__init__.py", "")
        _write_package(stub_root, "keysight/ads/__init__.py", "")
        _write_package(stub_root, "keysight/ads/dataset.py", stub_body)
        result_path = os.path.join(stub_root, "variables.json")
        env = {key: value for key, value in os.environ.items()
               if key != "HPEESOF_DIR"}
        env["PYTHONPATH"] = stub_root        # 只认假包，不掺本机 PYTHONPATH
        env["ADS_VARS_STUB_MODE"] = mode
        proc = subprocess.run(
            [sys.executable, self.script,
             self.dataset if dataset is None else dataset, result_path],
            env=env, capture_output=True, text=True, timeout=180)
        self.assertTrue(os.path.isfile(result_path),
                        "脚本无论成败都必须写出结果文件；stderr=%r"
                        % (proc.stderr,))
        with open(result_path, "r", encoding="utf-8") as handle:
            return json.load(handle)

    def test_enumerates_ivar_and_dvar_names(self):
        payload = self._run_script(_KEYSIGHT_STUB)
        self.assertTrue(payload["ok"], payload.get("reason"))
        # freq 是 ivar；S[1,1]/S[2,1] 有 .name；Vb 只能从 repr 剥出来
        self.assertEqual(payload["ivars"], ["freq"])
        self.assertEqual(payload["dvars"], ["S[1,1]", "S[2,1]", "Vb"])
        self.assertEqual(payload["variables"],
                         ["freq", "S[1,1]", "S[2,1]", "Vb"])

    def test_falls_back_to_values_when_varblocks_is_missing(self):
        payload = self._run_script(_KEYSIGHT_STUB, mode="values")
        self.assertTrue(payload["ok"], payload.get("reason"))
        self.assertEqual(payload["variables"],
                         ["freq", "S[1,1]", "S[2,1]", "Vb"])

    def test_one_broken_block_does_not_kill_the_read(self):
        payload = self._run_script(_KEYSIGHT_STUB, mode="blockerror")
        self.assertTrue(payload["ok"], payload.get("reason"))
        self.assertIn("freq", payload["ivars"])

    def test_all_blocks_broken_is_a_chinese_failure(self):
        payload = self._run_script(_KEYSIGHT_STUB, mode="allblockserror")
        self.assertFalse(payload["ok"])
        self.assertIn("变量块", payload["reason"])

    def test_missing_keysight_is_a_chinese_failure(self):
        payload = self._run_script(_KEYSIGHT_IMPORT_FAIL_STUB)
        self.assertFalse(payload["ok"])
        self.assertIn("keysight", payload["reason"])

    def test_missing_dataset_is_reported_without_opening(self):
        payload = self._run_script(_KEYSIGHT_STUB,
                                   dataset=os.path.join(self.tmpdir, "nope.ds"))
        self.assertFalse(payload["ok"])
        self.assertIn("数据集不存在", payload["reason"])


# ---------------------------------------------------------------------------
# 契约 §10 的形状 / 符号
# ---------------------------------------------------------------------------
class ExportsTest(unittest.TestCase):
    def test_list_variables_signature(self):
        signature = inspect.signature(dr.list_variables)
        self.assertEqual(list(signature.parameters), ["dataset", "timeout_s"])
        self.assertEqual(signature.parameters["timeout_s"].default, 60.0)
        self.assertEqual(signature.parameters["timeout_s"].kind,
                         inspect.Parameter.KEYWORD_ONLY)

    def test_reused_channel_helpers_exist(self):
        for name in ("find_ads_install", "_build_env", "_create_workdir",
                     "_run_child", "_load_result", "filter_dds_noise",
                     "list_variables"):
            with self.subTest(symbol=name):
                self.assertTrue(callable(getattr(dr, name)),
                                "dds_runner 必须提供可调用的 %s" % name)

    def test_create_workdir_makes_a_real_directory(self):
        path = dr._create_workdir("ads_dds_vars_unit_")
        try:
            self.assertTrue(os.path.isdir(path))
            self.assertTrue(os.path.basename(path).startswith(
                "ads_dds_vars_unit_"))
        finally:
            shutil.rmtree(path, ignore_errors=True)

    def test_embedded_script_constant(self):
        script = dr._VARS_CHILD_SCRIPT
        self.assertIsInstance(script, str)
        self.assertIn("keysight.ads.dataset", script)
        self.assertIn("json.dump", script)


# ---------------------------------------------------------------------------
# 发布包闸门：源码里不许出现盘符字面量的 ADS 路径
# ---------------------------------------------------------------------------
class HardcodedPathTest(unittest.TestCase):
    def test_touched_sources_have_no_drive_letter_ads_path(self):
        for path in (os.path.join(ROOT, "addon", "ads_agent", "dds_runner.py"),
                     os.path.abspath(__file__)):
            with self.subTest(path=os.path.basename(path)):
                with open(path, "r", encoding="utf-8",
                          errors="replace") as handle:
                    body = handle.read()
                hit = DRIVE_LETTER_ADS.search(body)
                self.assertIsNone(
                    hit, "命中硬编码安装路径闸门（%s）" % (hit.group(0) if hit else ""))


# ---------------------------------------------------------------------------
# 真实数据集冒烟：没装 ADS 的机器上必须跳过而不是失败
# ---------------------------------------------------------------------------
class RealDatasetSmokeTest(unittest.TestCase):
    def test_real_dataset_variables_are_non_empty(self):
        if os.environ.get("ADS_DDS_VARS_SKIP_REAL"):
            self.skipTest("ADS_DDS_VARS_SKIP_REAL 已设置，跳过真实数据集验证")
        try:
            install = dr.find_ads_install()
        except Exception as exc:  # noqa: BLE001 - 探测失败按"没装"处理
            install = None
            self.assertFalse(install, exc)
        if not install:
            self.skipTest("未探测到 ADS 安装，跳过真实数据集验证")
        dataset = _first_real_dataset(ROOT)
        if not dataset:
            self.skipTest("仓库里没有 .ds 样例，跳过真实数据集验证")

        result = dr.list_variables(dataset, timeout_s=180.0)
        _assert_contract_shape(self, result)
        self.assertTrue(result["ok"], result.get("reason"))
        self.assertTrue(result["variables"], "真实数据集必须读出变量")
        self.assertEqual(result["reason"], "")
        for name in result["variables"]:
            self.assertNotIn("(", name,
                             "数据集变量是方括号形态，圆括号应由 "
                             "dataset_var_to_expression 负责转换")


if __name__ == "__main__":
    unittest.main()
