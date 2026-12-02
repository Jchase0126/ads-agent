"""设计结果页「生成数据展示」入口回归（需要 PySide6，不需要 ADS / 网络）。

覆盖 P3 契约 §14.2：

* 结果页工具行多一颗「生成数据展示」按钮，数据源是 job artifacts 里的
  ``dataset_source``（老任务回退 ``dataset_path``）；
* 没有数据集 → 按钮置灰，tooltip 说明「该结果没有关联数据集，无法生成数据展示」；
* 有数据集 → 点击打开 ``dds_dialog.DdsDialog``，dataset 预填并自动取一次推荐；
  网络能力只能来自面板注入的 ``post_json``，本模块自己不 import urllib，
  所以测试里注入替身就等于证明「不会发真 HTTP」；
* ``DdsDialog`` 新增的 ``autofill_dataset`` 参数缺省时行为完全不变（空输入框、
  不起请求、生成按钮仍禁用）；
* 生成成功后多一颗「在 DDS 窗口中打开」（P3 §14.1 的 dds_open，后台线程）。
* 两个被改的模块都不许出现盘符字面量（发布包闸门同款正则）。

运行（需要一个装了 PySide6 的解释器）::

    python tests/test_dds_result_entry.py
"""

import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _harness import add_path, contains, eq, not_contains, ok, run  # noqa: E402

ADDON = add_path("addon", "ads_agent")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtWidgets import QApplication
except ImportError as _e:  # pragma: no cover
    print(f"需要 PySide6 才能运行本测试：{_e}")
    print("  pip install PySide6")
    sys.exit(2)

import dds_dialog  # noqa: E402
import result_page as rp  # noqa: E402
import uiscale as U  # noqa: E402

_APP = QApplication.instance() or QApplication([])

PAL = U.PALETTES["light"]

DATASET = "E:/ws/sim/Amp.ds"


# ---------------------------------------------------------------------------
# 替身
# ---------------------------------------------------------------------------


class _MockPost:
    """记录调用并返回预置响应；它就是唯一"网络"出口。"""

    def __init__(self, answer=None):
        self.calls = []
        self.answer = answer if answer is not None else {
            "ok": True,
            "suggestion": {"spec": {"version": 1, "dataset": DATASET,
                                    "plots": [{"kind": "rect",
                                               "expressions": ["dB(S(2,1))"]}]},
                           "notes": ["按 S 参数推荐了矩形图"]},
        }

    def __call__(self, path, payload, timeout):
        self.calls.append((path, payload, timeout))
        return self.answer


def _job(dataset=DATASET, traces=True):
    art = {}
    if traces:
        art["traces"] = {"dB(S(2,1))": {
            "x_name": "freq", "x_unit": "Hz", "y_name": "dB(S(2,1))",
            "y_unit": "dB", "x": [1.0, 2.0], "y": [3.0, 4.0],
            "n_points": 2, "n_points_raw": 2, "source": DATASET,
        }}
    if dataset is not None:
        art["dataset_source"] = dataset
    return {"job_id": "dj_dds_entry", "title": "T", "artifacts": art}


def _wait(pred, timeout=5.0):
    """等后台线程/信号落地：一边转事件循环一边看条件。"""
    end = time.time() + timeout
    while time.time() < end:
        _APP.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    _APP.processEvents()
    return pred()


class _TakenExec:
    """把 DdsDialog.exec 换成"记下对话框就返回"，测试里不真开模态窗口。"""

    def __init__(self):
        self.dialogs = []

    def __enter__(self):
        self._orig = dds_dialog.DdsDialog.exec

        def fake(dialog):
            self.dialogs.append(dialog)
            return 0

        dds_dialog.DdsDialog.exec = fake
        return self

    def __exit__(self, *exc):
        dds_dialog.DdsDialog.exec = self._orig
        return False


# ---------------------------------------------------------------------------
# 1) 结果页按钮
# ---------------------------------------------------------------------------


def test_button_disabled_without_dataset():
    row = rp.ResultPageRow(_job(dataset=None), PAL)
    ok(not row.display_btn.isEnabled(), "没有数据集时按钮必须置灰")
    eq(row.display_btn.text(), "生成数据展示")
    contains(row.display_btn.toolTip(), "该结果没有关联数据集，无法生成数据展示")
    eq(row._dataset_source, "")


def test_button_falls_back_to_dataset_path():
    job = _job(dataset=None)
    job["artifacts"]["dataset_path"] = "E:/ws/sim/Legacy.ds"
    row = rp.ResultPageRow(job, PAL)
    ok(row.display_btn.isEnabled(), "老任务只有 dataset_path 时也应可用")
    eq(row._dataset_source, "E:/ws/sim/Legacy.ds")


def test_button_enabled_with_dataset():
    row = rp.ResultPageRow(_job(), PAL)
    ok(row.display_btn.isEnabled(), "有数据集时按钮必须可点")
    contains(row.display_btn.toolTip(), "数据展示")
    eq(row._dataset_source, DATASET)


def test_click_opens_dialog_prefilled_and_suggests():
    mock = _MockPost()
    row = rp.ResultPageRow(_job(), PAL, post_json=mock)
    with _TakenExec() as taken:
        row.display_btn.click()
    eq(len(taken.dialogs), 1, "点击一次只应弹出一个对话框")
    dlg = taken.dialogs[0]
    eq(dlg.dataset_edit.text(), DATASET, "dataset 必须预填进对话框")
    ok(_wait(lambda: bool(mock.calls)), "应自动请求一次推荐")
    eq(mock.calls[0][0], "/dds/suggest")
    eq(mock.calls[0][1].get("dataset"), DATASET)
    ok(_wait(lambda: "version" in dlg.spec_edit.toPlainText()),
       "推荐规格应填进 JSON 预览")
    ok(not hasattr(rp, "urllib"),
       "结果页自己不许发 HTTP：网络只能走注入的 post_json")


def test_disabled_button_click_does_nothing():
    mock = _MockPost()
    row = rp.ResultPageRow(_job(dataset=None), PAL, post_json=mock)
    with _TakenExec() as taken:
        row.display_btn.click()
    eq(len(taken.dialogs), 0)
    eq(mock.calls, [])


# ---------------------------------------------------------------------------
# 2) DdsDialog 的 autofill_dataset
# ---------------------------------------------------------------------------


def test_dialog_default_behavior_unchanged():
    dlg = dds_dialog.DdsDialog()
    eq(dlg.autofill_dataset, "", "不传参数时不应有任何预填")
    eq(dlg.dataset_edit.text(), "")
    eq(dlg.spec_edit.toPlainText(), "")
    ok(not dlg.render_btn.isEnabled(), "没推荐前生成按钮必须禁用")
    eq(dlg._suggest_worker, None, "不传参数时不应自己起请求")
    ok(dlg.open_dds_btn.isHidden(), "没生成前不应出现「在 DDS 中打开」")


def test_autofill_triggers_suggest_and_fills_spec():
    mock = _MockPost()
    dlg = dds_dialog.DdsDialog(None, post_json=mock, autofill_dataset=DATASET)
    eq(dlg.dataset_edit.text(), DATASET)
    ok(_wait(lambda: bool(mock.calls)), "带 dataset 时应自动取推荐")
    eq(mock.calls[0][0], "/dds/suggest")
    ok(_wait(lambda: "version" in dlg.spec_edit.toPlainText()))
    ok(_wait(lambda: dlg.render_btn.isEnabled()), "推荐回来后应允许生成")


def test_autofill_without_post_json_does_not_crash():
    dlg = dds_dialog.DdsDialog(None, autofill_dataset=DATASET)
    eq(dlg.dataset_edit.text(), DATASET)
    eq(dlg._suggest_worker, None, "没有 post_json 时不应自己起请求")
    ok(not dlg.render_btn.isEnabled())


def test_render_result_exposes_open_in_dds():
    mock = _MockPost({"ok": True, "dds_path": "E:/ws/sim/Amp_out.dds"})
    dlg = dds_dialog.DdsDialog(None, post_json=mock)
    dlg.spec_edit.setPlainText('{"version": 1, "dataset": "%s", '
                               '"plots": [{"kind": "rect", '
                               '"expressions": ["dB(S(2,1))"]}]}' % DATASET)
    dlg._on_render()
    ok(_wait(lambda: bool(mock.calls)), "点生成应发出 /dds/render")
    eq(mock.calls[0][0], "/dds/render")
    ok(_wait(lambda: not dlg.open_dds_btn.isHidden()),
       "生成成功后应出现「在 DDS 窗口中打开」")
    eq(dlg._last_dds_path, "E:/ws/sim/Amp_out.dds")


# ---------------------------------------------------------------------------
# 3) 发布包闸门同款：不许写死盘符字面量
# ---------------------------------------------------------------------------


def test_no_hardcoded_machine_paths():
    pattern = re.compile(r"[A-Za-z]:[\\/]+ADS\b")
    for mod in (dds_dialog, rp):
        with open(mod.__file__, encoding="utf-8") as f:
            src = f.read()
        ok(not pattern.search(src), f"{mod.__name__} 出现了盘符字面量")
    # 本文件里的路径样例也不能命中闸门
    with open(__file__, encoding="utf-8") as f:
        ok(not pattern.search(f.read()), "测试文件自身出现了盘符字面量")


def test_no_qt_blocking_network_in_entry():
    """入口模块只能"请求一次、后台线程跑"，绝不能同步 open url。"""
    with open(rp.__file__, encoding="utf-8") as f:
        src = f.read()
    not_contains(src, "urllib.request")
    not_contains(src, "urlopen")


if __name__ == "__main__":
    run(globals())
