# -*- coding: utf-8 -*-
"""run_optimization 在 agent._run_local_tool 的派发接线（离线，不碰 ADS）。

契约（唯一事实来源）：``docs/specs/优化回路接口契约.md`` §1.5 / §3。

本文件验证 lead 第二波接线的三件事：

  * 派发路由：``Turn._run_local_tool("run_optimization", ...)`` 调到
    ``tools.run_optimization_handler``，并透传本轮 cancel_event（契约 §3
    取消链：编排器点间检查该事件 → cancelled+partial）；
  * 作业登记生命周期：调用期间作业在 ``Turn.current_jobs()`` 里可见
    （kind="optimization"），工作线程退出后登记被清除；
  * 兜底保真：未知本地工具仍回「未知的本地工具」，接线不遮蔽原有分支；
    真实 handler 的参数拒绝路径不留孤儿登记。

handler 本体的校验/轮询/摘要行为由 tests/test_opt_tool_schema.py 覆盖，
这里全程用替身 handler，不启动编排器线程。

运行::

    python -X utf8 -m unittest tests.test_opt_agent_wiring -v
    python -X utf8 tests/test_opt_agent_wiring.py
"""

import json
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from _harness import add_path  # noqa: E402  （隔离 + 路径）

# backend 是扁平模块布局（backend/ 里的模块互相 import 时不带包名）。
add_path("backend")

import agent  # noqa: E402
import tools  # noqa: E402


def _noop_emit(_event):
    return None


class OptAgentWiringTest(unittest.TestCase):
    """_run_local_tool 对 run_optimization 的派发与登记。"""

    def _make_turn(self):
        cfg = {"max_tool_steps": 3}
        return agent.Turn(cfg, history=[])

    # ---- 派发路由 + cancel_event 透传 -----------------------------------
    def test_dispatch_reaches_handler_with_turn_cancel_event(self):
        turn = self._make_turn()
        calls = []

        def _stub(cfg, args, cancel_event=None, *, on_job_state=None):
            calls.append({"cfg": cfg, "args": args, "cancel_event": cancel_event})
            on_job_state("opt_x", "running")
            on_job_state("opt_x", "settled")
            return {"ok": True, "state": "done", "job_id": "opt_x"}

        with mock.patch.object(tools, "run_optimization_handler", _stub):
            result = turn._run_local_tool(
                "run_optimization", {"workspace": "w", "library": "l",
                                     "cell": "c"}, _noop_emit)
        self.assertEqual(result, {"ok": True, "state": "done", "job_id": "opt_x"})
        self.assertEqual(len(calls), 1)
        # cancel_event 必须是本轮 Turn 的事件本体（取消链由此接通）。
        self.assertIs(calls[0]["cancel_event"], turn.cancel_event)
        self.assertIs(calls[0]["cfg"], turn.cfg)
        self.assertEqual(calls[0]["args"]["cell"], "c")

    # ---- 登记生命周期 ----------------------------------------------------
    def test_registration_visible_during_call_and_cleared_after(self):
        turn = self._make_turn()
        snapshot_during = []

        def _stub(cfg, args, cancel_event=None, *, on_job_state=None):
            on_job_state("opt_actual", "running")
            snapshot_during.extend(turn.current_jobs())
            on_job_state("opt_actual", "settled")
            return {"ok": True}

        with mock.patch.object(tools, "run_optimization_handler", _stub):
            turn._run_local_tool("run_optimization", {}, _noop_emit)
        self.assertEqual(len(snapshot_during), 1)
        entry = snapshot_during[0]
        self.assertEqual(entry["name"], "run_optimization")
        self.assertEqual(entry["kind"], "optimization")
        self.assertEqual(entry["state"], "running")
        self.assertEqual(entry["job_id"], "opt_actual")
        self.assertEqual(turn.current_jobs(), [])

    def test_registration_retained_until_timed_out_worker_settles(self):
        turn = self._make_turn()
        callbacks = []

        def _stub(cfg, args, cancel_event=None, *, on_job_state=None):
            callbacks.append(on_job_state)
            on_job_state("opt_actual", "running")
            on_job_state("opt_actual", "cancel_requested")
            return {"job_id": "opt_actual", "wait_timeout": True}

        with mock.patch.object(tools, "run_optimization_handler", _stub):
            out = turn._run_local_tool("run_optimization", {}, _noop_emit)
        self.assertTrue(out["wait_timeout"])
        self.assertEqual(turn.current_jobs()[0]["state"], "cancel_requested")
        callbacks[0]("opt_actual", "settled")
        self.assertEqual(turn.current_jobs(), [])

    def test_cancel_receipt_and_ads_use_actual_job_id(self):
        turn = self._make_turn()
        turn.register_job("opt_actual", "run_optimization", kind="optimization")
        turn.cancel()
        with mock.patch.object(tools, "cancel_ads_jobs",
                               return_value={"running": ["opt_actual"]}) as cancel:
            receipt = turn.propagate_cancel()
        cancel.assert_called_once_with(turn.cfg, ["opt_actual"])
        self.assertEqual(receipt["optimization"]["opt_actual"]["state"],
                         "cancel_requested")
        self.assertEqual(turn.current_jobs()[0]["state"], "cancel_requested")

    def test_summary_keeps_best_and_partial_point_values(self):
        point = {"params": {"W": 5.25}, "metrics": {"dB(S(1,1))": -18.4}}
        summary = agent._summarize_tool_result("run_optimization", {
            "best_point": point, "points_tail": [point], "progress": {"sims_done": 3},
        })
        self.assertEqual(summary["best_point"], point)
        self.assertEqual(summary["points_tail"], [point])
        self.assertEqual(summary["progress"], {"sims_done": 3})

    def test_incomplete_import_blocks_structured_optimization(self):
        for source in ("SCHEMATIC_IMPORT_STATUS=INCOMPLETE",
                       "SCHEMATIC_ADS_MAPPING_STATUS=BLOCKED"):
            with self.subTest(source=source):
                turn = self._make_turn()
                messages = [{"role": "user", "content": source}]
                call = {"id": "opt1", "function": {"name": "run_optimization",
                                                  "arguments": "{}"}}
                with mock.patch.object(turn, "_run_local_tool") as run:
                    turn._run_tool_call(messages, call, _noop_emit)
                run.assert_not_called()
                result = json.loads(messages[-1]["content"])
                self.assertEqual(result["source_status"], "INCOMPLETE_OR_MAPPING_BLOCKED")

    # ---- 兜底与孤儿登记 --------------------------------------------------
    def test_unknown_tool_still_falls_through(self):
        turn = self._make_turn()
        result = turn._run_local_tool("definitely_not_a_tool", {}, _noop_emit)
        self.assertIn("未知的本地工具", str(result.get("error", "")))

    def test_real_handler_invalid_args_leaves_no_orphan_registration(self):
        """真实 handler 的参数拒绝路径（缺 workspace）不开作业、不留登记。"""
        turn = self._make_turn()
        result = turn._run_local_tool("run_optimization", {}, _noop_emit)
        self.assertIn("error", result)
        self.assertEqual(turn.current_jobs(), [])

    def test_tool_is_dispatchable_as_local(self):
        """run_optimization 必须在 LOCAL_TOOLS 里，否则根本进不了本地分支。"""
        self.assertTrue(tools.is_local("run_optimization"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
