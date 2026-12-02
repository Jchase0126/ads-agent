"""Two-Mode RF Design: config / server / panel UI & ChatWorker payload tests.

Run: python tests/test_design_mode_ui.py
"""

from __future__ import annotations

import http.client
import io
import json
import os
import shutil
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _harness import add_path, contains, eq, ok, run  # noqa: E402

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

add_path("backend")
add_path("addon", "ads_agent")

import config as config_mod  # noqa: E402
import server as server_mod  # noqa: E402

try:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QComboBox
    import panel as panel_mod

    HAS_QT = True
except ImportError:  # pragma: no cover
    HAS_QT = False
    QApplication = None
    QComboBox = None
    panel_mod = None


if HAS_QT:
    APP = QApplication.instance() or QApplication([])
    panel_mod.AgentPanelWidget.reload_config = lambda self: None
    panel_mod.AgentPanelWidget._maybe_check_updates_on_start = lambda self: None


def _make_panel(w: int = 520, h: int = 640):
    widget = panel_mod.AgentPanelWidget()
    widget.resize(w, h)
    widget.show()
    APP.processEvents()
    return widget


def _load_ini_text(ini_text: str) -> dict:
    """Write ini_text to a temp file and load via config.load() without touching repo files."""
    with tempfile.TemporaryDirectory(prefix="ads_design_mode_") as tmpdir:
        ini_path = os.path.join(tmpdir, "config.ini")
        with open(ini_path, "w", encoding="utf-8") as fh:
            fh.write(ini_text)
        prev = os.environ.get("ADS_AGENT_CONFIG")
        os.environ["ADS_AGENT_CONFIG"] = ini_path
        try:
            return config_mod.load()
        finally:
            if prev is None:
                os.environ.pop("ADS_AGENT_CONFIG", None)
            else:
                os.environ["ADS_AGENT_CONFIG"] = prev


# ---------------------------------------------------------------------------
# 1. backend/config.py & config.example.ini
# ---------------------------------------------------------------------------

def test_normalize_design_mode_valid_and_fallback():
    eq(config_mod.DESIGN_MODES, ("auto", "library", "explore"))
    eq(config_mod.DEFAULTS["design_mode"], "auto")

    eq(config_mod.normalize_design_mode("auto"), "auto")
    eq(config_mod.normalize_design_mode("library"), "library")
    eq(config_mod.normalize_design_mode("explore"), "explore")
    eq(config_mod.normalize_design_mode("  AUTO  "), "auto")
    eq(config_mod.normalize_design_mode("Library"), "library")
    eq(config_mod.normalize_design_mode("EXPLORE\n"), "explore")

    for bad in (None, "", "   ", "unknown", "mode1", 0, 123, True, False, ["explore"], {}):
        eq(config_mod.normalize_design_mode(bad), "auto", f"invalid {bad!r} must fallback to auto")


def test_config_load_design_mode_from_temp_ini():
    base_ads = "[ads]\ntoken = test-token-design-mode-unit-0123456789\n\n"

    for raw, expected in (
        ("auto", "auto"),
        ("library", "library"),
        ("explore", "explore"),
        ("LIBRARY", "library"),
        ("  Explore  ", "explore"),
        ("invalid_value", "auto"),
        ("", "auto"),
    ):
        cfg = _load_ini_text(f"{base_ads}[agent]\ndesign_mode = {raw}\n")
        eq(cfg["design_mode"], expected, f"[agent] design_mode={raw!r} -> {expected!r}")

    cfg_missing = _load_ini_text(f"{base_ads}[agent]\nmax_tool_steps = 100\n")
    eq(cfg_missing["design_mode"], "auto", "missing design_mode must default to auto")


def test_config_example_ini_loads_auto_and_documents_modes():
    example_path = os.path.join(REPO_ROOT, "config.example.ini")
    ok(os.path.isfile(example_path), "config.example.ini must exist")

    with open(example_path, encoding="utf-8") as fh:
        raw_text = fh.read()
    contains(raw_text, "design_mode = auto", "config.example.ini should declare design_mode = auto")
    contains(raw_text, "library", "config.example.ini should document library mode")
    contains(raw_text, "explore", "config.example.ini should document explore mode")

    # Copy to temp dir before config.load() so repo config.example.ini is never touched.
    with tempfile.TemporaryDirectory(prefix="ads_example_ini_") as tmpdir:
        copy_path = os.path.join(tmpdir, "config.ini")
        shutil.copyfile(example_path, copy_path)
        prev = os.environ.get("ADS_AGENT_CONFIG")
        os.environ["ADS_AGENT_CONFIG"] = copy_path
        try:
            cfg = config_mod.load()
        finally:
            if prev is None:
                os.environ.pop("ADS_AGENT_CONFIG", None)
            else:
                os.environ["ADS_AGENT_CONFIG"] = prev
    eq(cfg["design_mode"], "auto")


# ---------------------------------------------------------------------------
# 2. backend/server.py (/config and /chat)
# ---------------------------------------------------------------------------

def test_server_config_status_exposes_design_mode():
    saved_cfg = dict(server_mod.CFG)
    try:
        server_mod.CFG["design_mode"] = "auto"
        eq(server_mod._config_status()["design_mode"], "auto")

        server_mod.CFG["design_mode"] = "library"
        eq(server_mod._config_status()["design_mode"], "library")

        server_mod.CFG["design_mode"] = "EXPLORE"
        eq(server_mod._config_status()["design_mode"], "explore")

        server_mod.CFG["design_mode"] = "bogus"
        eq(server_mod._config_status()["design_mode"], "auto")
    finally:
        server_mod.CFG.clear()
        server_mod.CFG.update(saved_cfg)


def test_server_chat_passes_normalized_design_mode_via_turn_cfg():
    saved_cfg = dict(server_mod.CFG)
    saved_turn = server_mod.agent.Turn
    captured: list[dict] = []

    class _FakeTurn:
        def __init__(self, cfg, messages, allow_python=True, model=None, turn_id=None):
            self.turn_id = turn_id
            captured.append(
                {
                    "cfg_design_mode": cfg.get("design_mode"),
                    "cfg_is_global": cfg is server_mod.CFG,
                    "messages": messages,
                    "allow_python": allow_python,
                    "model": model,
                    "turn_id": turn_id,
                }
            )

        def run(self, emit):
            emit({"type": "done"})

        def cancel(self):
            pass

    token = "test-design-mode-server-token-9876543210"
    tmpdir = tempfile.TemporaryDirectory(prefix="ads_server_mode_")
    tmp_ini = os.path.join(tmpdir.name, "config.ini")
    with open(tmp_ini, "w", encoding="utf-8") as fh:
        fh.write(f"[ads]\ntoken = {token}\n[agent]\ndesign_mode = library\n")
    prev_cfg_env = os.environ.get("ADS_AGENT_CONFIG")
    os.environ["ADS_AGENT_CONFIG"] = tmp_ini
    server_mod.CFG.update(
        {
            "ads_token": token,
            "llm_model": "test-model",
            "llm_models": ["test-model"],
            "llm_profiles": {"test-model": {"base_url": "https://example.invalid", "api_key": "", "enabled": True}},
            "design_mode": "library",
        }
    )
    server_mod.agent.Turn = _FakeTurn
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server_mod.Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    def _post_chat(body: dict) -> tuple[int, str]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request(
                "POST",
                "/chat",
                body=json.dumps(body).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    server_mod.ads_auth.TOKEN_HEADER: token,
                },
            )
            resp = conn.getresponse()
            return resp.status, resp.read().decode("utf-8", errors="replace")
        finally:
            conn.close()

    def _get_config() -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request(
                "GET",
                "/config",
                headers={server_mod.ads_auth.TOKEN_HEADER: token},
            )
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()

    try:
        # GET /config reflects CFG["design_mode"]
        status, cfg_resp = _get_config()
        eq(status, 200)
        eq(cfg_resp["design_mode"], "library")

        # 1) Explicit explore overrides CFG default without mutating global CFG
        status, _ = _post_chat(
            {"messages": [{"role": "user", "content": "hi"}], "design_mode": "EXPLORE"}
        )
        eq(status, 200)
        eq(captured[-1]["cfg_design_mode"], "explore")
        ok(not captured[-1]["cfg_is_global"], "turn_cfg must be a copy, not global CFG")
        eq(server_mod.CFG["design_mode"], "library", "global CFG must not be mutated per turn")

        # 2) Omitted design_mode inherits CFG default ("library")
        status, _ = _post_chat({"messages": [{"role": "user", "content": "hi"}]})
        eq(status, 200)
        eq(captured[-1]["cfg_design_mode"], "library")

        # 3) Invalid design_mode falls back to "auto"
        status, _ = _post_chat(
            {"messages": [{"role": "user", "content": "hi"}], "design_mode": "not-a-mode"}
        )
        eq(status, 200)
        eq(captured[-1]["cfg_design_mode"], "auto")
    finally:
        httpd.shutdown()
        httpd.server_close()
        server_mod.agent.Turn = saved_turn
        server_mod.CFG.clear()
        server_mod.CFG.update(saved_cfg)
        if prev_cfg_env is None:
            os.environ.pop("ADS_AGENT_CONFIG", None)
        else:
            os.environ["ADS_AGENT_CONFIG"] = prev_cfg_env
        tmpdir.cleanup()


# ---------------------------------------------------------------------------
# 3. addon/ads_agent/panel.py (Qt offscreen, guarded if PySide6 absent)
# ---------------------------------------------------------------------------

def test_qt_design_mode_combo_options_and_switching():
    if not HAS_QT:
        print("  (skipping Qt test: PySide6 unavailable)")
        return
    widget = _make_panel(w=520, h=640)
    try:
        combo = widget.findChild(QComboBox, "chat.design_mode")
        ok(combo is not None, "chat.design_mode QComboBox must exist")
        ok(combo is widget.design_mode_combo, "widget.design_mode_combo must match objectName chat.design_mode")
        eq(combo.count(), 3)
        items = [(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())]
        eq(
            items,
            [
                ("自动模式", "auto"),
                ("拓扑库", "library"),
                ("探索边界", "explore"),
            ],
        )
        eq(combo.currentIndex(), 0)
        eq(widget.current_design_mode(), "auto")
        contains(combo.toolTip(), "自动模式")
        contains(combo.toolTip(), "拓扑库")
        contains(combo.toolTip(), "探索边界")

        # Switch through all 3 modes
        combo.setCurrentIndex(1)
        eq(widget.current_design_mode(), "library")
        combo.setCurrentIndex(2)
        eq(widget.current_design_mode(), "explore")
        combo.setCurrentIndex(0)
        eq(widget.current_design_mode(), "auto")

        # Config sync applies when user hasn't manually changed the combo
        # (stub _spawn_cfg_worker so _edit_saved_model does not spawn a real QThread)
        widget._spawn_cfg_worker = lambda payload, path, callback: None
        widget._on_config_loaded({"design_mode": "library", "model": "m1", "models": ["m1"]})
        eq(widget.current_design_mode(), "library")

        # Once user explicitly activates a choice, late /config won't overwrite it
        combo.setCurrentIndex(2)
        widget._on_design_mode_activated(2)
        widget._on_config_loaded({"design_mode": "auto", "model": "m1", "models": ["m1"]})
        eq(widget.current_design_mode(), "explore")

        # Never-raise guarantee if combo attribute is absent or broken
        saved_combo = widget.design_mode_combo
        try:
            widget.design_mode_combo = None
            eq(widget.current_design_mode(), "auto")
        finally:
            widget.design_mode_combo = saved_combo
    finally:
        widget.close()


def test_qt_design_mode_responsive_no_clipping():
    if not HAS_QT:
        print("  (skipping Qt test: PySide6 unavailable)")
        return
    try:
        for scale in (1, 1.35, 1.75):
            panel_mod.U._cache["scale"] = scale
            widget = _make_panel(w=panel_mod.U.px(485), h=panel_mod.U.px(600))
            widget._active_model = "very-long-model-name-for-elision-check-2026"
            for dark in (False, True):
                widget.dark = dark
                widget._apply_theme()
                for width in (330, 390, 485, 760, 1000):
                    widget.resize(panel_mod.U.px(width), panel_mod.U.px(600))
                    widget.reflow()
                    APP.processEvents()
                    visible = [
                        c
                        for c in (
                            widget.allow_python,
                            widget.design_mode_combo,
                            widget.model_shortcut,
                            widget.context_usage,
                            widget.attach_btn,
                            widget.cut_btn,
                            widget.copy_btn,
                            widget.paste_btn,
                            widget.clear_btn,
                            widget.send,
                        )
                        if c.isVisible()
                    ]
                    if width >= 390:
                        ok(
                            widget.design_mode_combo.isVisible(),
                            f"design_mode_combo should be visible at width={width}, scale={scale}",
                        )
                    for ctrl in visible:
                        ok(
                            widget.input_frame.rect().contains(ctrl.geometry()),
                            f"{ctrl.objectName() or type(ctrl).__name__} overflows composer at width={width}, scale={scale}",
                        )
                    for left, right in zip(visible, visible[1:]):
                        ok(
                            left.geometry().right() < right.geometry().left(),
                            f"composer controls overlap at width={width}, scale={scale}",
                        )
            widget.close()
    finally:
        panel_mod.U.refresh()


def test_qt_chat_worker_payload_and_panel_send():
    if not HAS_QT:
        print("  (skipping Qt test: PySide6 unavailable)")
        return

    # 1) Backwards-compatible construction (3 positional args) defaults to "auto"
    w_default = panel_mod.ChatWorker([{"role": "user", "content": "hi"}], True, "glm-4.6")
    eq(w_default._design_mode, "auto")
    eq(w_default._build_payload()["design_mode"], "auto")

    # 2) Explicit design_mode & invalid fallback
    w_explore = panel_mod.ChatWorker(
        [{"role": "user", "content": "hi"}], False, "glm-4.6", design_mode="EXPLORE"
    )
    eq(w_explore._design_mode, "explore")
    eq(w_explore._build_payload()["design_mode"], "explore")

    w_invalid = panel_mod.ChatWorker(
        [{"role": "user", "content": "hi"}], True, "glm-4.6", design_mode="bogus"
    )
    eq(w_invalid._design_mode, "auto")

    # 3) Wire serialization in ChatWorker.run()
    captured_reqs: list[dict] = []

    class _FakeResp:
        def __init__(self):
            self._buf = io.BytesIO(b'data: {"type": "done"}\n\n')

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read1(self, n):
            return self._buf.read(n)

        def close(self):
            pass

    class _FakeOpener:
        def open(self, req, timeout=None):
            captured_reqs.append(
                {
                    "url": req.full_url,
                    "body": json.loads(req.data.decode("utf-8")),
                }
            )
            return _FakeResp()

    orig_opener = panel_mod._LOOPBACK
    panel_mod._LOOPBACK = _FakeOpener()
    try:
        events: list[dict] = []
        w_explore.event_received.connect(events.append)
        w_explore.run()
        eq(len(captured_reqs), 1)
        ok(captured_reqs[0]["url"].endswith("/chat"))
        eq(captured_reqs[0]["body"]["design_mode"], "explore")
        eq(captured_reqs[0]["body"]["allow_python"], False)
        eq(captured_reqs[0]["body"]["model"], "glm-4.6")
        eq(events, [{"type": "done"}])
    finally:
        panel_mod._LOOPBACK = orig_opener

    # 4) Panel _on_send() passes current_design_mode() to ChatWorker
    widget = _make_panel(w=520, h=640)
    orig_worker_cls = panel_mod.ChatWorker
    launched: list[dict] = []

    class _SpyWorker(panel_mod.QObject):
        event_received = panel_mod.Signal(dict)
        failed = panel_mod.Signal(str)
        finished = panel_mod.Signal()

        def __init__(self, messages, allow_python, model, parent=None, design_mode="auto"):
            super().__init__(parent)
            launched.append(
                {
                    "messages": messages,
                    "allow_python": allow_python,
                    "model": model,
                    "design_mode": design_mode,
                }
            )

        def start(self):
            pass

        def isRunning(self):
            return False

    try:
        panel_mod.ChatWorker = _SpyWorker
        widget._active_model = "glm-4.6"
        widget.design_mode_combo.setCurrentIndex(2)  # explore
        widget.input.setPlainText("设计一个宽带匹配网络")
        widget._on_send()
        eq(len(launched), 1)
        eq(launched[0]["design_mode"], "explore")

        # 5) Legacy 4-arg test stub without design_mode kwarg still works
        legacy_calls: list[tuple] = []

        class _LegacyStubWorker(panel_mod.QObject):
            event_received = panel_mod.Signal(dict)
            failed = panel_mod.Signal(str)
            finished = panel_mod.Signal()

            def __init__(self, messages, allow_python, model, parent=None):
                super().__init__(parent)
                legacy_calls.append((messages, allow_python, model))

            def start(self):
                pass

            def isRunning(self):
                return False

        panel_mod.ChatWorker = _LegacyStubWorker
        widget.input.setPlainText("兼容旧替身测试")
        widget._on_send()
        eq(len(legacy_calls), 1)
    finally:
        panel_mod.ChatWorker = orig_worker_cls
        widget.close()


if __name__ == "__main__":
    raise SystemExit(run(globals(), "Two-Mode RF Design UI & Server"))
