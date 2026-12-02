# -*- coding: utf-8 -*-
"""DDS 两个 HTTP endpoint 的处理函数（2026-11-05，P2）。

只测 ``_handle_dds_suggest`` / ``_handle_dds_render`` 的参数校验与分发，
不真起 HTTP 服务、不真跑渲染子进程（runner/suggest 都 mock）——那是
tests/test_dds_runner.py 与真机验收 V5 的职责。
"""

import os
import sys
import tempfile
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "backend"))

import server  # noqa: E402


def _eq(a, b, msg=""):
    if a != b:
        raise AssertionError(f"{msg}: {a!r} != {b!r}")


class DdsEndpointValidationTest(unittest.TestCase):
    def test_suggest_requires_dataset(self):
        payload, code = server._handle_dds_suggest({})
        _eq(code, 400, "缺 dataset 应 400")
        _eq(True, "dataset" in payload["error"], "错误文案点名 dataset")

    def test_suggest_rejects_relative_path(self):
        payload, code = server._handle_dds_suggest({"dataset": "foo.ds"})
        _eq(code, 400, "相对路径应 400")
        _eq(True, "绝对路径" in payload["error"], "错误文案点名绝对路径")

    def test_suggest_rejects_missing_file(self):
        payload, code = server._handle_dds_suggest(
            {"dataset": os.path.join(tempfile.gettempdir(), "no_such_ds_9x.ds")})
        _eq(code, 400, "文件不存在应 400")
        _eq(True, "不存在" in payload["error"], "错误文案点名不存在")

    def test_render_requires_spec_object(self):
        for bad in (None, {}, [], "x"):
            payload, code = server._handle_dds_render({"spec": bad})
            _eq(code, 400, f"spec={bad!r} 应 400")
            _eq(True, "spec" in payload["error"], "错误文案点名 spec")

    def test_render_empty_body(self):
        payload, code = server._handle_dds_render({})
        _eq(code, 400, "缺 spec 应 400")


class DdsEndpointDispatchTest(unittest.TestCase):
    """runner / suggest 模块替换成假件，验证分发与状态码。"""

    def setUp(self):
        self._orig_runner_loader = server.agent._load_dds_runner
        self._orig_suggest_loader = server._load_dds_suggest
        self.calls = []

        class _FakeRunner:
            def list_variables(self, dataset, *, timeout_s=60.0):
                self.calls.append(("vars", dataset))
                return {"ok": True, "variables": ["freq", "S[1,1]"]}

            def run_display(self, spec, *, timeout_s=300.0, cancel_event=None):
                self.calls.append(("render", spec, timeout_s))
                return {"ok": True, "dds_path": "x_display.dds", "plots": 1}

        fake_runner = _FakeRunner()
        fake_runner.calls = self.calls
        server.agent._load_dds_runner = lambda: fake_runner

        fake_suggest = types.SimpleNamespace(
            suggest_spec=lambda dataset, variables: {"ok": True, "plots": []})
        server._load_dds_suggest = lambda: fake_suggest

    def tearDown(self):
        server.agent._load_dds_runner = self._orig_runner_loader
        server._load_dds_suggest = self._orig_suggest_loader

    def test_suggest_happy_path(self):
        payload, code = server._handle_dds_suggest(
            {"dataset": os.path.abspath(__file__)})
        _eq(code, 200, "合法入参应 200")
        _eq(True, payload["ok"], "ok 字段")
        _eq(["freq", "S[1,1]"], payload["variables"]["variables"], "变量透传")
        _eq([], payload["suggestion"]["plots"], "推荐透传")
        _eq(("vars", os.path.abspath(__file__)), self.calls[0], "runner 收到 dataset")

    def test_render_happy_path_passes_timeout(self):
        payload, code = server._handle_dds_render({"spec": {"plots": []}})
        _eq(code, 200, "ok=true 应 200")
        _eq("x_display.dds", payload["dds_path"], "结果原样返回")
        _eq(300.0, self.calls[0][2], "默认超时 300 秒")

    def test_render_respects_body_timeout(self):
        server._handle_dds_render({"spec": {"plots": []}, "timeout_s": 42})
        _eq(42.0, self.calls[0][2], "body 里的 timeout_s 生效")

    def test_render_maps_failure_to_422(self):
        class _Fail:
            def run_display(self, spec, *, timeout_s=300.0, cancel_event=None):
                return {"ok": False, "reason": "数据集不存在"}
        server.agent._load_dds_runner = lambda: _Fail()
        payload, code = server._handle_dds_render({"spec": {"plots": []}})
        _eq(code, 422, "渲染失败应 422 而不是 500")
        _eq("数据集不存在", payload["reason"], "原因透传")


class DdsSuggestLoaderTest(unittest.TestCase):
    def test_loader_returns_module_with_suggest_spec(self):
        module = server._load_dds_suggest()
        _eq(True, callable(getattr(module, "suggest_spec", None)),
           "加载器必须给出 suggest_spec（文件路径加载也要成功）")


if __name__ == "__main__":
    raise SystemExit(unittest.main())
