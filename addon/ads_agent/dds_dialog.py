# -*- coding: utf-8 -*-
"""数据展示窗口生成对话框（2026-11-05，P2 面板入口）。

用户在面板点「数据展示」按钮弹出本对话框：选一个 .ds 数据集 → 后端
/dds/suggest 返回变量与推荐规格 → 规格落进可编辑 JSON 预览 → 点「生成」
走 /dds/render（独立子进程渲染 .dds）。渲染可能耗时几十秒，必须在后台
线程跑、用信号回 GUI 线程，绝不能冻结面板。

本模块刻意不 import panel（panel 反向 import 本模块），后端地址/鉴权由
调用方注入 ``post_json(path, payload, timeout) -> dict``（失败时抛异常）。
样式沿 result_page.PointsDialog 的做法：U.dialog_css + 可继承父级 _pal。
"""

import json
import os
import threading

from PySide6.QtCore import Qt, QObject, Signal
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

import uiscale as U


def _open_in_dds(path):
    """让真 DDS 窗口打开 ``path``（P3 §14.1 的 dds_open，两级策略、fail-soft）。

    延迟 import：dds_open 是 P3 才落盘的模块，缺它不应该连带本对话框起不来。
    """
    try:
        import dds_open
    except ImportError as e:  # pragma: no cover — 只有发布包缺文件才会走到
        return {"ok": False,
                "reason": f"当前版本没有 dds_open 模块，无法在 DDS 中打开：{e}"}
    return dds_open.open_data_display({"dds_path": path})


class _SuggestWorker(QObject):
    """后台线程：推荐 + 渲染共用，一次只跑一件事。"""

    done = Signal(str, dict)  # (kind, payload)；kind: "suggest" | "render"

    def __init__(self, kind, fn, parent=None):
        super().__init__(parent)
        self._kind = kind
        self._fn = fn

    def start(self):
        def run():
            try:
                self.done.emit(self._kind, {"ok": True, "data": self._fn()})
            except Exception as e:  # noqa: BLE001 — 网络/后端错误都要落到界面
                self.done.emit(self._kind, {"ok": False,
                                            "error": f"{type(e).__name__}: {e}"})
        threading.Thread(target=run, daemon=True).start()


class DdsDialog(QDialog):
    """数据展示窗口生成：dataset → 推荐 → 可编辑规格 → 生成 .dds。"""

    def __init__(self, parent=None, post_json=None, autofill_dataset=None):
        super().__init__(parent)
        self._post_json = post_json  # (path, payload, timeout) -> dict
        inherited = getattr(parent, "_pal", None)
        if callable(inherited):
            inherited = inherited()
        self._pal = inherited or U.PALETTES["light"]
        self.setStyleSheet(U.dialog_css(self._pal))
        self.setWindowTitle("生成数据展示窗口 (.dds)")
        self.resize(U.px(640), U.px(560))
        self._suggest_worker = None
        self._render_worker = None
        self._open_worker = None
        self._last_dds_path = ""

        lay = QVBoxLayout(self)
        lay.setContentsMargins(U.px(18), U.px(18), U.px(18), U.px(18))
        lay.setSpacing(U.px(10))

        heading = QLabel("数据展示窗口生成")
        heading.setStyleSheet(f"font-size:{U.fs('hero')}px;font-weight:bold;")
        lay.addWidget(heading)

        hint = QLabel("选一个仿真数据集（.ds），先获取推荐规格，可手工微调后生成。"
                      "直角/堆叠图只画实数量，复数量请用 dB()/mag()/phase() 包裹。")
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color:{self._pal['subtle']};font-size:{U.fs('tiny')}px;")
        lay.addWidget(hint)

        row = QHBoxLayout()
        row.addWidget(QLabel("数据集："))
        self.dataset_edit = QLineEdit()
        self.dataset_edit.setPlaceholderText(r"D:\...\workspace\...\xxx.ds")
        row.addWidget(self.dataset_edit, 1)
        browse_btn = QPushButton("浏览…")
        browse_btn.clicked.connect(self._browse)
        row.addWidget(browse_btn)
        lay.addLayout(row)

        btn_row = QHBoxLayout()
        self.suggest_btn = QPushButton("获取推荐")
        self.suggest_btn.clicked.connect(self._on_suggest)
        btn_row.addWidget(self.suggest_btn)
        btn_row.addStretch(1)
        lay.addLayout(btn_row)

        lay.addWidget(QLabel("展示规格（JSON，可编辑）："))
        self.spec_edit = QPlainTextEdit()
        self.spec_edit.setFont(U.qfont("tiny"))
        lay.addWidget(self.spec_edit, 1)

        self.render_btn = QPushButton("生成 .dds")
        self.render_btn.setEnabled(False)
        self.render_btn.clicked.connect(self._on_render)
        lay.addWidget(self.render_btn)

        self.result_label = QLabel("")
        self.result_label.setWordWrap(True)
        self.result_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        self.result_label.setStyleSheet(f"font-size:{U.fs('tiny')}px;")
        lay.addWidget(self.result_label)

        self.open_btn = QPushButton("打开所在文件夹")
        self.open_btn.setVisible(False)
        self.open_btn.clicked.connect(self._open_folder)
        lay.addWidget(self.open_btn)

        # P3 §14.2：生成成功后可直接在真 DDS 窗口里打开（dds_open 两级策略，
        # fail-soft）。模块缺失时按钮点下去也只给提示，不影响本对话框其余功能。
        self.open_dds_btn = QPushButton("在 DDS 窗口中打开")
        self.open_dds_btn.setVisible(False)
        self.open_dds_btn.setToolTip(
            "优先用 ADS 进程内桥打开；不可用时退回 Windows 文件关联")
        self.open_dds_btn.clicked.connect(self._on_open_dds)
        lay.addWidget(self.open_dds_btn)

        # 设计结果页入口（P3）：把该结果自己的 .ds 带进来并自动取一次推荐。
        # 不传（默认 None）时行为与从前完全一致：输入框为空、不发任何请求。
        self.autofill_dataset = (str(autofill_dataset).strip()
                                 if autofill_dataset else "")
        if self.autofill_dataset:
            self.dataset_edit.setText(self.autofill_dataset)
            if callable(self._post_json):
                self._on_suggest()

    # ---- actions --------------------------------------------------------

    def _browse(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择仿真数据集", "", "ADS 数据集 (*.ds);;所有文件 (*)")
        if path:
            self.dataset_edit.setText(path)
            self._on_suggest()

    def _on_suggest(self):
        dataset = self.dataset_edit.text().strip()
        if not dataset:
            self._show_result("请先选择数据集（.ds）。", False)
            return
        if self._suggest_worker is not None:
            return  # 已有请求在跑
        self._show_result("正在枚举变量并生成推荐…", False)
        self.suggest_btn.setEnabled(False)
        self._suggest_worker = _SuggestWorker(
            "suggest",
            lambda: self._post_json("/dds/suggest", {"dataset": dataset}, 90),
            self)
        self._suggest_worker.done.connect(self._on_suggest_done)
        self._suggest_worker.start()

    def _on_suggest_done(self, kind, payload):
        self._suggest_worker = None
        self.suggest_btn.setEnabled(True)
        if not payload.get("ok"):
            self._show_result(f"推荐失败：{payload.get('error')}", False)
            return
        data = payload.get("data") or {}
        if not data.get("ok"):
            self._show_result(f"推荐失败：{data.get('error') or '后端返回异常'}", False)
            return
        suggestion = data.get("suggestion") or {}
        spec = suggestion.get("spec") if isinstance(suggestion, dict) and "spec" in suggestion else suggestion
        self.spec_edit.setPlainText(json.dumps(spec, ensure_ascii=False, indent=2))
        notes = suggestion.get("notes") or [] if isinstance(suggestion, dict) else []
        text = "已生成推荐规格，可直接「生成 .dds」或先修改 JSON。"
        if notes:
            text += "\n" + "\n".join("· " + str(n) for n in notes[:4])
        self._show_result(text, False)
        self.render_btn.setEnabled(True)

    def _on_render(self):
        if self._render_worker is not None:
            return
        raw = self.spec_edit.toPlainText().strip()
        try:
            spec = json.loads(raw)
        except Exception as e:  # noqa: BLE001 — JSON 错误就地提示
            self._show_result(f"规格不是合法 JSON：{e}", False)
            return
        if not isinstance(spec, dict):
            self._show_result("规格必须是一个 JSON 对象。", False)
            return
        self._show_result("正在生成 .dds（可能需要几十秒，请勿关闭窗口）…", False)
        self.render_btn.setEnabled(False)
        self.suggest_btn.setEnabled(False)
        self._render_worker = _SuggestWorker(
            "render",
            lambda: self._post_json("/dds/render", {"spec": spec}, 360),
            self)
        self._render_worker.done.connect(self._on_render_done)
        self._render_worker.start()

    def _on_render_done(self, kind, payload):
        self._render_worker = None
        self.render_btn.setEnabled(True)
        self.suggest_btn.setEnabled(True)
        if not payload.get("ok"):
            self._show_result(f"生成失败：{payload.get('error')}", False)
            return
        data = payload.get("data") or {}
        if not data.get("ok"):
            problems = data.get("problems") or []
            text = data.get("reason") or "生成失败（渲染器未给出具体原因）"
            if problems:
                text += "\n" + "\n".join("· " + str(p) for p in problems[:6])
            self._show_result(text, False)
            return
        dds_path = str(data.get("dds_path") or "")
        self._last_dds_path = dds_path
        text = f"已生成：{dds_path}"
        notes = data.get("notes") or []
        degraded = data.get("degraded") or []
        extra = [f"· {n}" for n in notes[:4]] + \
                [f"· 降级：{d.get('detail') or d}" for d in degraded[:4]]
        if extra:
            text += "\n" + "\n".join(extra)
        self._show_result(text, True)
        self.open_btn.setVisible(bool(dds_path))
        self.open_dds_btn.setVisible(bool(dds_path))

    def _on_open_dds(self):
        """在真 DDS 窗口打开刚生成的 .dds（后台线程：exec_python 桥可能慢）。"""
        if self._open_worker is not None or not self._last_dds_path:
            return
        self._show_result("正在让 DDS 打开该文件…", False)
        self._open_worker = _SuggestWorker(
            "open", lambda: _open_in_dds(self._last_dds_path), self)
        self._open_worker.done.connect(self._on_open_dds_done)
        self._open_worker.start()

    def _on_open_dds_done(self, kind, payload):
        self._open_worker = None
        if not payload.get("ok"):
            self._show_result(f"打开失败：{payload.get('error')}", False)
            return
        res = payload.get("data") or {}
        if res.get("ok"):
            how = "进程内桥" if res.get("how") == "exec_python" else "文件关联"
            self._show_result(f"已在 DDS 中打开（{how}）：{self._last_dds_path}", True)
        else:
            self._show_result(str(res.get("reason") or "打开失败"), False)

    # ---- helpers --------------------------------------------------------

    def _show_result(self, text, ok):
        self.result_label.setText(text)
        color = self._pal.get("ok", "#2e7d32") if ok else self._pal["subtle"]
        self.result_label.setStyleSheet(
            f"font-size:{U.fs('tiny')}px;color:{color};")

    def _open_folder(self):
        path = self.result_label.text()
        # dds_path 已存在 result 文本第一行，从「已生成：」后取
        for line in path.splitlines():
            if line.startswith("已生成："):
                folder = os.path.dirname(line[len("已生成："):].strip())
                if folder and os.path.isdir(folder):
                    os.startfile(folder)  # noqa: S606 — Windows 资源管理器
                return
