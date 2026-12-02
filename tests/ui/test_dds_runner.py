"""DDS 子进程 runner 离线测试（不需要 ADS / keysight，不真的起 DDS 子进程）。

契约（唯一事实来源）：
``docs/specs/数据展示窗口生成接口契约.md`` §4 / §7 用例 6-10。
子进程与安装探测全部用 mock 隔离；临时目录一律 ``tempfile`` 生成。

运行::

    python -X utf8 -m pytest tests/test_dds_runner.py -q
    python -X utf8 tests/test_dds_runner.py
"""

import json
import os
import subprocess
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(HERE)
for _path in (HERE, ROOT, os.path.join(ROOT, "addon", "ads_agent")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

# 契约 §0 铁律 1：dds_runner 顶层只允许标准库；这行 import 即验证。
import dds_runner as dr  # noqa: E402


DATASET = "D:/work/sim_run/CG_from_S.ds"

FAKE_INSTALL = {
    "root": "Z:/fake/ADS2027",
    "python": "Z:/fake/ADS2027/tools/python/python.exe",
    "packages": "Z:/fake/ADS2027/tools/python/packages",
}

VALID_RESULT = {
    "ok": True,
    "dds_path": "D:/work/sim_run/CG_from_S_display.dds",
    "plots": 1,
    "traces": 2,
    "valid": 2,
    "invalid": 0,
    "reason": "",
}


def _spec():
    """契约 §1 的 DisplaySpec，字段给全（runner 即使内部 normalize 也合法）。"""
    return {
        "version": 1,
        "dataset": DATASET,
        "page": "显示",
        "skeleton": {"kind": "blank", "trim_extra_plots": True},
        "plots": [{
            "kind": "rect",
            "title": "S21 (dB)",
            "expressions": ["dB(S(2,1))"],
            "markers": [],
        }],
        "grid": {"rows": 1, "cols": 1},
        "output": {"dir": "D:/work/sim_run", "name": "CG_from_S_display"},
    }


def _completed(cmd=None):
    """像 subprocess.CompletedProcess 的返回值（returncode=0，无输出）。"""
    return subprocess.CompletedProcess(args=list(cmd or []), returncode=0,
                                       stdout="", stderr="")


# 契约 §4.4 的四类噪音
NOISE_LINES = [
    "The DDS file failed to load correctly:",
    'Unable to find "CG_from_S.ds", resorting to "other.ds" as the default dataset.',
    "ERROR: Failed to change default dataset directory.",
    "QThreadStorage: entry 7 destroyed before end of thread",
]

NORMAL_LINES = [
    "[ads-agent] 开始生成数据展示",
    "[dds] saved CG_from_S_display.dds",
    "WARNING: unrelated-正常日志应当保留",
]


# ---------------------------------------------------------------------------
# 契约 §4.4 / §7.6 —— 噪音过滤
# ---------------------------------------------------------------------------
class FilterDdsNoiseTest(unittest.TestCase):
    def test_filters_all_four_noise_lines_and_keeps_normal_lines(self):
        raw = "\n".join(NORMAL_LINES[:1] + NOISE_LINES + NORMAL_LINES[1:])
        out = dr.filter_dds_noise(raw)
        self.assertIsInstance(out, str)
        for noise in NOISE_LINES:
            with self.subTest(noise=noise):
                self.assertNotIn(noise, out)
        for keep in NORMAL_LINES:
            with self.subTest(keep=keep):
                self.assertIn(keep, out)

    def test_noise_only_text_has_nothing_left(self):
        out = dr.filter_dds_noise("\n".join(NOISE_LINES))
        self.assertIsInstance(out, str)
        for noise in NOISE_LINES:
            self.assertNotIn(noise, out)

    def test_empty_text_returns_empty_string(self):
        out = dr.filter_dds_noise("")
        self.assertIsInstance(out, str)
        self.assertFalse(out.strip())


# ---------------------------------------------------------------------------
# 契约 §4.2 / §7.7 —— 安装探测绝不抛异常
# ---------------------------------------------------------------------------
class FindAdsInstallTest(unittest.TestCase):
    def test_missing_env_dir_does_not_raise(self):
        with mock.patch.dict(os.environ, {"HPEESOF_DIR": r"Z:\nope"}):
            try:
                install = dr.find_ads_install()
            except Exception as exc:  # noqa: BLE001 - 契约要求绝不抛
                self.fail(f"find_ads_install 在路径不存在时抛了异常: {exc!r}")
        # 未命中返回 None；命中则必须是契约 §4.2 的 dict 形状
        if install is not None:
            self.assertIsInstance(install, dict)
            for key in ("root", "python", "packages"):
                self.assertIn(key, install)
                self.assertTrue(install[key])


# ---------------------------------------------------------------------------
# 契约 §4.3 / §7.8 —— 找不到 ADS 安装
# ---------------------------------------------------------------------------
class RunDisplayMissingInstallTest(unittest.TestCase):
    def test_returns_false_with_reason(self):
        with mock.patch.object(dr, "find_ads_install", return_value=None) as probe:
            result = dr.run_display(_spec(), timeout_s=5.0)
        self.assertTrue(probe.called, "run_display 必须调用 find_ads_install")
        self.assertIsInstance(result, dict)
        self.assertFalse(result["ok"])
        reason = result.get("reason")
        self.assertIsInstance(reason, str)
        self.assertIn("未找到 ADS 安装", reason)


# ---------------------------------------------------------------------------
# 契约 §4.3 / §7.9-10 —— 结果文件
# ---------------------------------------------------------------------------
class RunDisplayResultFileTest(unittest.TestCase):
    @staticmethod
    def _result_path(cmd):
        cmd = list(cmd)
        self_index = cmd.index("--result")
        return cmd[self_index + 1]

    def _fake_run_writing(self, payload):
        """模拟子进程：把 payload 写进 --result 指向的结果文件。"""

        def _fake(*args, **kwargs):
            cmd = args[0] if args else kwargs.get("args")
            cmd = list(cmd or [])
            path = self._result_path(cmd)
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                if isinstance(payload, str):
                    fh.write(payload)
                else:
                    json.dump(payload, fh, ensure_ascii=False)
            return _completed(cmd)

        return _fake

    @staticmethod
    def _fake_run_without_result(*args, **kwargs):
        cmd = args[0] if args else kwargs.get("args")
        return _completed(cmd)

    def _run(self, side_effect):
        with mock.patch.object(dr, "find_ads_install",
                               return_value=FAKE_INSTALL), \
                mock.patch.object(dr.subprocess, "run", side_effect=side_effect):
            return dr.run_display(_spec(), timeout_s=5.0)

    def test_missing_result_file_returns_false(self):
        result = self._run(self._fake_run_without_result)
        self.assertIsInstance(result, dict)
        self.assertFalse(result["ok"])
        reason = result.get("reason")
        self.assertIsInstance(reason, str)
        self.assertTrue(reason.strip(), "失败必须有非空中文 reason")

    def test_valid_result_file_is_returned_and_defaults_filled(self):
        payload = dict(VALID_RESULT)          # 故意不含 notes/degraded/markers
        result = self._run(self._fake_run_writing(payload))
        self.assertIsInstance(result, dict)
        self.assertTrue(result["ok"])
        # 「原样返回」：核心字段不被改写
        self.assertEqual(result["dds_path"], VALID_RESULT["dds_path"])
        self.assertEqual(result["plots"], VALID_RESULT["plots"])
        self.assertEqual(result["traces"], VALID_RESULT["traces"])
        self.assertEqual(result["valid"], VALID_RESULT["valid"])
        # 缺失字段被补齐成空集合
        for key in ("notes", "degraded", "markers"):
            with self.subTest(field=key):
                self.assertIn(key, result)
                self.assertIsInstance(result[key], list)
                self.assertEqual(result[key], [])

    def test_result_without_ok_is_treated_as_false(self):
        payload = dict(VALID_RESULT)
        del payload["ok"]
        result = self._run(self._fake_run_writing(payload))
        self.assertIsInstance(result, dict)
        self.assertFalse(result["ok"], "契约 §4.3.5：ok 缺失按 False 处理")
        for key in ("notes", "degraded", "markers"):
            self.assertIn(key, result)

    def test_unparseable_result_file_returns_false(self):
        result = self._run(self._fake_run_writing("这不是 JSON"))
        self.assertIsInstance(result, dict)
        self.assertFalse(result["ok"])
        reason = result.get("reason")
        self.assertIsInstance(reason, str)
        self.assertTrue(reason.strip(), "解析失败必须给出非空 reason")


# ---------------------------------------------------------------------------
# 契约 §4.1 —— 必须导出的符号
# ---------------------------------------------------------------------------
class RunnerExportsTest(unittest.TestCase):
    def test_runner_error_is_a_runtime_error(self):
        self.assertTrue(issubclass(dr.DdsRunnerError, RuntimeError))

    def test_required_callables_are_exported(self):
        for name in ("find_ads_install", "run_display", "filter_dds_noise"):
            with self.subTest(symbol=name):
                self.assertTrue(callable(getattr(dr, name)),
                                f"dds_runner 必须导出可调用的 {name}")


if __name__ == "__main__":
    unittest.main()
