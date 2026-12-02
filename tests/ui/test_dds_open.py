# -*- coding: utf-8 -*-
"""dds_open.open_data_display 的纯逻辑测试（P3，契约 §14.1）。

不依赖 PySide6 / keysight / 真实 ADS：exec_python 链往 sys.modules 注入假
``keysight.ads.de.app.dds``；startfile 兜底 monkeypatch ``os.startfile``。
每个用例结束后清理注入物，不污染其它测试。
"""

import os
import sys
import tempfile
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "backend"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..",
                                "addon", "ads_agent"))

import dds_open  # noqa: E402


def _eq(a, b, msg=""):
    if a != b:
        raise AssertionError(f"{msg}: {a!r} != {b!r}")


_KEYSIGTH_CHAIN = ["keysight", "keysight.ads", "keysight.ads.de",
                   "keysight.ads.de.app", "keysight.ads.de.app.dds"]


def _inject_fake_dds(exec_python):
    """把假的 keysight.ads.de.app.dds 注入 sys.modules，返回原状态以便恢复。"""
    saved = {name: sys.modules.get(name) for name in _KEYSIGTH_CHAIN}
    # 逐级包：from a.b.c import d 需要 a/b/c 都在 sys.modules 且 c 有属性 d
    chain = types.SimpleNamespace()
    for name in _KEYSIGTH_CHAIN[:-1]:
        mod = types.ModuleType(name)
        sys.modules[name] = mod
    sys.modules["keysight"].ads = sys.modules["keysight.ads"]
    sys.modules["keysight.ads"].de = sys.modules["keysight.ads.de"]
    sys.modules["keysight.ads.de"].app = sys.modules["keysight.ads.de.app"]
    fake_dds = types.SimpleNamespace(exec_python=exec_python)
    sys.modules["keysight.ads.de.app"].dds = fake_dds
    sys.modules["keysight.ads.de.app.dds"] = fake_dds
    return saved


class DdsOpenValidationTest(unittest.TestCase):
    def test_missing_arg(self):
        out = dds_open.open_data_display({})
        _eq(False, out["ok"], "缺参应 ok=False")
        _eq(True, "dds_path" in out["reason"], "错误文案点名 dds_path")

    def test_relative_path(self):
        out = dds_open.open_data_display({"dds_path": "foo.dds"})
        _eq(False, out["ok"], "相对路径应 ok=False")
        _eq(True, "绝对路径" in out["reason"], "错误文案点名绝对路径")

    def test_missing_file(self):
        path = os.path.join(tempfile.gettempdir(), "no_such_dds_9x.dds")
        out = dds_open.open_data_display({"dds_path": path})
        _eq(False, out["ok"], "文件不存在应 ok=False")
        _eq(True, "不存在" in out["reason"], "错误文案点名不存在")


class DdsOpenBridgeTest(unittest.TestCase):
    """exec_python 进程内桥：假模块注入 sys.modules。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dds_open_test_")
        self.dds = os.path.join(self.tmp, "x_display.dds")
        with open(self.dds, "w", encoding="utf-8") as f:
            f.write("// fake dds")

    def tearDown(self):
        # 只清理本测试注入的键，绝不误删环境里真实的 keysight 模块
        for name in _KEYSIGTH_CHAIN:
            sys.modules.pop(name, None)

    def test_exec_python_happy_path(self):
        calls = []

        def fake_exec(cmd):
            calls.append(cmd)
            return None

        _inject_fake_dds(fake_exec)
        out = dds_open.open_data_display({"dds_path": self.dds})
        _eq(True, out["ok"], "桥可用应 ok=True")
        _eq("exec_python", out["how"], "应走 exec_python")
        _eq(1, len(calls), "exec_python 应被调用一次")
        _eq(True, self.dds in calls[0], "命令字符串应包含 dds_path")
        _eq(True, "open_dds_file" in calls[0], "命令字符串用 open_dds_file")

    def test_exec_python_raises_falls_back_to_startfile(self):
        def boom(cmd):
            raise RuntimeError("DDS 不在线")

        _inject_fake_dds(boom)
        started = []
        orig = getattr(os, "startfile", None)
        os.startfile = lambda p: started.append(p)
        try:
            out = dds_open.open_data_display({"dds_path": self.dds})
        finally:
            if orig is None:
                del os.startfile
            else:
                os.startfile = orig
        _eq(True, out["ok"], "桥抛异常应静默兜底成功")
        _eq("startfile", out["how"], "应落到 startfile")
        _eq([self.dds], started, "startfile 收到原路径")


class DdsOpenStartfileTest(unittest.TestCase):
    """无 keysight 模块：startfile 兜底。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dds_open_test_")
        self.dds = os.path.join(self.tmp, "y_display.dds")
        with open(self.dds, "w", encoding="utf-8") as f:
            f.write("// fake dds")
        # 保证测试期间没有假 keysight 残留（别的用例注入后没清干净也不影响）
        self._saved = {n: sys.modules.pop(n) for n in _KEYSIGTH_CHAIN
                       if n in sys.modules and not hasattr(sys.modules[n],
                                                           "__path__")}
        self._orig_startfile = getattr(os, "startfile", None)

    def tearDown(self):
        if self._orig_startfile is None:
            if hasattr(os, "startfile"):
                del os.startfile
        else:
            os.startfile = self._orig_startfile
        for name, mod in self._saved.items():
            sys.modules[name] = mod

    def test_no_keysight_falls_back_to_startfile(self):
        started = []
        os.startfile = lambda p: started.append(p)
        out = dds_open.open_data_display({"dds_path": self.dds})
        _eq(True, out["ok"], "无 keysight 应 startfile 兜底成功")
        _eq("startfile", out["how"], "how=startfile")
        _eq([self.dds], started, "startfile 收到原路径")

    def test_startfile_failure(self):
        def fail(p):
            raise OSError("没有关联程序")

        os.startfile = fail
        out = dds_open.open_data_display({"dds_path": self.dds})
        _eq(False, out["ok"], "startfile 失败应 ok=False")
        _eq(True, "失败" in out["reason"], "reason 是人话")


if __name__ == "__main__":
    raise SystemExit(unittest.main())
