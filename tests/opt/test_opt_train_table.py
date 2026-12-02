"""优化训练点表（backend/opt_train_table.py）的离线行为回归。

覆盖契约 §5.3（B 的验收项）：
* verified（三账全过、diagnostic_only 为假）才入表；非 verified 一律拒绝
  （running / failed / completed_with_issues / 查无记录四种都拦）；
* query 过滤：workspace+cell、design_fingerprint、ts 升序、limit 截断；
* log 维数值原样往返 —— 本模块不取 log10（变换归编排器，契约 §1.3）；
* 原子追加：模拟"replace 之前被杀"→ 磁盘仍是完整旧 JSONL，无 .tmp 残留；
* 缺参数 / 缺指标 / 失败点在 load_history_matrix 元数据行里标 skipped 原因。

纪律：全程离线，不触 ADS；仿真记录一律用 sim_records 的公开入口
begin/complete/fail 在临时数据根（ADS_AGENT_DATA_DIR）里真实落盘，
不手写记录 JSON —— 这样测的门禁就是线上真正会跑到的路径。

运行::

    python -m unittest tests.test_opt_train_table -v
    python tests/test_opt_train_table.py        # 等价（run_tests.py 走这条）
"""

import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(HERE)
for _p in (HERE, os.path.join(ROOT, "backend")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import _harness  # noqa: F401  # 统一 UTF-8 输出 + 数据根兜底隔离（仓库约定）
import paths  # noqa: E402
import sim_records  # noqa: E402
import opt_train_table as tt  # noqa: E402

_WS = "D:/ADS/opt_wrk"
_WS_OTHER = "E:/ADS/other_wrk"
_CELL = "LNA_OPT"


def _begin(workspace: str = _WS, cell: str = _CELL) -> str:
    """走 begin() 落一份 running 状态的执行记录，返回 simulation_id。"""
    return sim_records.begin({
        "workspace": workspace, "library": "AI_lib", "cell": cell,
        "view": "schematic", "netlist_sha": "deadbeefcafe0001"})


def _complete(sim_id: str, workspace: str = _WS,
              cell: str = _CELL, data_dir: str | None = None) -> str:
    """三账全过 → state=completed、diagnostic_only=False 的已验证记录。

    注意：sim_records.complete() 返回的是记录 dict，这里只回传 sim_id，
    免得调用方把整份记录塞进 payload 的 simulation_id 槽位。
    """
    dataset = os.path.join(data_dir or os.environ["ADS_AGENT_DATA_DIR"],
                           f"ds_{sim_id}.ds")
    with open(dataset, "wb") as stream:
        stream.write(b"!opt dataset\n" + os.urandom(64))
    sim_records.complete(
        sim_id, dataset_path=dataset, netlist_sha="deadbeefcafe0001",
        process_exit=0, dataset_ok=True, controller_trace_ok=True,
        workspace=workspace)
    return sim_id


def _fail(sim_id: str) -> str:
    """仿真失败 → state=failed、diagnostic_only=True。"""
    sim_records.fail(sim_id, "hpeesofsim: no DC path to ground")
    return sim_id


def _with_issues(sim_id: str, workspace: str = _WS,
                 cell: str = _CELL) -> dict:
    """算完才崩（0xC0000409）→ completed_with_issues + diagnostic_only。"""
    dataset = os.path.join(os.environ["ADS_AGENT_DATA_DIR"],
                           f"ds_{sim_id}.ds")
    with open(dataset, "wb") as stream:
        stream.write(b"!partial dataset\n" + os.urandom(64))
    record = sim_records.complete(
        sim_id, dataset_path=dataset, netlist_sha="deadbeefcafe0001",
        process_exit=3221226505, dataset_ok=True, controller_trace_ok=True,
        workspace=workspace)
    # 防呆：确认这条记录真的处于"算完才崩"状态，别让断言空转。
    assert record["state"] == "completed_with_issues"
    assert record["diagnostic_only"] is True
    return sim_id


def _payload(sim_id: str, *, workspace: str = _WS, cell: str = _CELL,
             fingerprint: str = "fp_0001", **over) -> dict:
    """契约 §1.1 形状的合法 payload；L 是以自然值存储的 log 维。"""
    payload = {
        "simulation_id": sim_id,
        "workspace": workspace,
        "library": "AI_lib",
        "cell": cell,
        "view": "schematic",
        "design_fingerprint": fingerprint,
        "netlist_sha": "deadbeefcafe0001",
        "params": {"W": {"value": 2.0, "unit": "um", "log": False},
                   "L": {"value": 0.5, "unit": None, "log": True}},
        "metrics": {"gain_dB": 18.5, "nf_dB": 1.2},
        "objective": -18.5,
        "feasible": True,
        "failure_kind": None,
    }
    payload.update(over)
    return payload


class TrainTableCase(unittest.TestCase):
    """每个用例一个独立临时数据根，结束后恢复环境变量。"""

    def setUp(self):
        self.prev_data_dir = os.environ.get("ADS_AGENT_DATA_DIR")
        self.data_dir = tempfile.mkdtemp(prefix="ads_opt_tt_")
        os.environ["ADS_AGENT_DATA_DIR"] = self.data_dir

    def tearDown(self):
        shutil.rmtree(self.data_dir, ignore_errors=True)
        if self.prev_data_dir is None:
            os.environ.pop("ADS_AGENT_DATA_DIR", None)
        else:
            os.environ["ADS_AGENT_DATA_DIR"] = self.prev_data_dir

    def _table_file(self, workspace: str = _WS, cell: str = _CELL) -> str:
        """按模块约定推算的 JSONL 落点（独立算 sha，不借被测代码）。"""
        sha16 = hashlib.sha256(workspace.encode("utf-8")).hexdigest()[:16]
        return os.path.join(self.data_dir, "opt_points", sha16,
                            cell + ".jsonl")


class TestProvenanceGate(TrainTableCase):
    """契约 §5.3 第 1 条：verified 才入表，非 verified 拒绝。"""

    def test_verified_record_enters_table(self):
        sim_id = _complete(_begin())
        point_id = tt.append_point(_payload(sim_id))
        self.assertEqual(point_id, str(point_id))
        self.assertEqual(len(point_id), 12)
        int(point_id, 16)  # uuid4 hex 前 12 位：纯十六进制

        rows = tt.query_points(_WS, _CELL)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["point_id"], point_id)
        self.assertEqual(row["simulation_id"], sim_id)
        # 行内含全部键（契约 §1.1）：含 workspace 原文与 design_fingerprint。
        for key in ("point_id", "simulation_id", "workspace", "library",
                    "cell", "view", "design_fingerprint", "netlist_sha", "params", "metrics",
                    "objective", "feasible", "failure_kind", "ts",
                    "provenance"):
            self.assertIn(key, row)
        self.assertEqual(row["workspace"], _WS)
        self.assertEqual(row["design_fingerprint"], "fp_0001")
        self.assertEqual(row["netlist_sha"], "deadbeefcafe0001")
        self.assertEqual(row["view"], "schematic")
        self.assertEqual(row["params"]["L"],
                         {"value": 0.5, "unit": None, "log": True})
        self.assertEqual(row["metrics"], {"gain_dB": 18.5, "nf_dB": 1.2})
        self.assertIs(row["feasible"], True)
        self.assertIsNone(row["failure_kind"])
        # 入库凭证可回溯到执行记录的核对结果。
        self.assertEqual(row["provenance"]["state"], "completed")
        self.assertTrue(row["provenance"]["simulated_at"])

        # 落盘布局：data_root()/opt_points/<sha16(workspace)>/<cell>.jsonl
        path = self._table_file()
        self.assertTrue(os.path.isfile(path))
        with open(path, encoding="utf-8") as stream:
            lines = [json.loads(line) for line in stream if line.strip()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["point_id"], point_id)

    def test_missing_or_replaced_dataset_rejected(self):
        for removed in (False, True):
            with self.subTest(removed=removed):
                sim_id = _complete(_begin())
                dataset = sim_records.get(sim_id)["dataset_path"]
                if removed:
                    os.unlink(dataset)
                else:
                    with open(dataset, "ab") as stream:
                        stream.write(b"\nchanged after simulation\n")

                with self.assertRaisesRegex(tt.TrainTableError, "数据集"):
                    tt.append_point(_payload(sim_id))

        self.assertEqual(tt.query_points(_WS, _CELL), [])
        self.assertFalse(os.path.exists(self._table_file()))

    def test_running_record_rejected(self):
        sim_id = _begin()  # 只 begin，未 complete：state=running
        with self.assertRaises(tt.TrainTableError) as ctx:
            tt.append_point(_payload(sim_id))
        self.assertIn("running", str(ctx.exception))
        self.assertEqual(tt.query_points(_WS, _CELL), [])
        self.assertFalse(os.path.exists(self._table_file()))

    def test_failed_record_rejected(self):
        sim_id = _fail(_begin())
        with self.assertRaises(tt.TrainTableError):
            tt.append_point(_payload(sim_id))
        self.assertEqual(tt.query_points(_WS, _CELL), [])

    def test_completed_with_issues_rejected(self):
        # 算完才崩：completed_with_issues + diagnostic_only=True，同样不进表。
        sim_id = _with_issues(_begin())
        with self.assertRaises(tt.TrainTableError) as ctx:
            tt.append_point(_payload(sim_id))
        self.assertIn("diagnostic_only", str(ctx.exception))
        self.assertEqual(tt.query_points(_WS, _CELL), [])

    def test_missing_record_rejected(self):
        # 格式合法但磁盘上查无此记录 —— 不接受调用方自填的 simulation_id。
        bogus = "0" * 32
        with self.assertRaises(tt.TrainTableError) as ctx:
            tt.append_point(_payload(bogus))
        self.assertIn("没有可信执行记录", str(ctx.exception))
        self.assertEqual(tt.query_points(_WS, _CELL), [])


class TestPayloadValidation(TrainTableCase):
    """门禁之外的字段校验：坏 payload 在入表前就该被拦下。"""

    def setUp(self):
        super().setUp()
        self.sim_id = _complete(_begin())

    def test_missing_required_text_fields(self):
        for key in ("workspace", "library", "cell", "design_fingerprint", "netlist_sha"):
            payload = _payload(self.sim_id)
            payload.pop(key)
            with self.assertRaises(tt.TrainTableError, msg=key):
                tt.append_point(payload)
        self.assertEqual(tt.query_points(_WS, _CELL), [])

    def test_rejects_execution_record_for_other_design_or_netlist(self):
        mismatches = {"workspace": _WS_OTHER, "library": "Other_lib",
                      "cell": "Other_cell", "view": "layout", "netlist_sha": "other"}
        for key, value in mismatches.items():
            with self.subTest(key=key):
                with self.assertRaisesRegex(tt.TrainTableError, key):
                    tt.append_point(_payload(self.sim_id, **{key: value}))
        self.assertEqual(tt.query_points(_WS, _CELL), [])

    def test_non_dict_payload(self):
        with self.assertRaises(tt.TrainTableError):
            tt.append_point(["not", "a", "dict"])

    def test_nan_and_bool_values_rejected(self):
        nan = float("nan")
        with self.assertRaises(tt.TrainTableError):
            tt.append_point(_payload(self.sim_id, params={
                "W": {"value": nan, "unit": None, "log": False}}))
        with self.assertRaises(tt.TrainTableError):
            tt.append_point(_payload(self.sim_id, objective=nan))
        with self.assertRaises(tt.TrainTableError):
            tt.append_point(_payload(self.sim_id, metrics={"nf_dB": "1.2"}))
        with self.assertRaises(tt.TrainTableError):
            tt.append_point(_payload(self.sim_id, feasible=1))

    def test_failed_point_requires_failure_kind(self):
        sim_id2 = _complete(_begin())
        with self.assertRaises(tt.TrainTableError):
            tt.append_point(_payload(sim_id2, feasible=False))
        # 带 failure_kind 的失败点可以入库，供策略层避让。
        pid = tt.append_point(_payload(
            sim_id2, feasible=True and False, failure_kind="no_dc_path"))
        rows = tt.query_points(_WS, _CELL)
        self.assertEqual(len(rows), 1)
        self.assertIs(rows[0]["feasible"], False)
        self.assertEqual(rows[0]["failure_kind"], "no_dc_path")
        self.assertEqual(rows[0]["point_id"], pid)

    def test_bad_limit(self):
        for bad in (0, -1, 1.5, True):
            with self.assertRaises(tt.TrainTableError, msg=repr(bad)):
                tt.query_points(_WS, _CELL, limit=bad)


class TestQuery(TrainTableCase):
    """契约 §5.3 第 3 条：query 过滤 / ts 升序 / limit 截断。"""

    def _seed(self, ts: str, *, workspace: str = _WS, cell: str = _CELL,
              fingerprint: str = "fp_0001") -> str:
        sim_id = _complete(_begin(workspace, cell), workspace)
        return tt.append_point(_payload(
            sim_id, workspace=workspace, cell=cell, fingerprint=fingerprint,
            ts=ts))

    def test_order_and_filters(self):
        # 乱序时间戳入库，查询必须按 ts 升序回来。
        self._seed("2026-11-11T10:00:03")
        self._seed("2026-11-11T10:00:01")
        self._seed("2026-11-11T10:00:02", fingerprint="fp_0002")
        rows = tt.query_points(_WS, _CELL)
        self.assertEqual([r["ts"] for r in rows],
                         ["2026-11-11T10:00:01", "2026-11-11T10:00:02",
                          "2026-11-11T10:00:03"])
        # fingerprint 再过滤。
        rows = tt.query_points(_WS, _CELL, design_fingerprint="fp_0002")
        self.assertEqual([r["ts"] for r in rows], ["2026-11-11T10:00:02"])
        self.assertEqual(rows[0]["design_fingerprint"], "fp_0002")
        # 查无此指纹 → 空。
        self.assertEqual(
            tt.query_points(_WS, _CELL, design_fingerprint="fp_ffff"), [])

    def test_workspace_and_cell_isolation(self):
        self._seed("2026-11-11T10:00:01")
        self._seed("2026-11-11T10:00:02", workspace=_WS_OTHER)
        self._seed("2026-11-11T10:00:03", cell="PA_OPT")
        self.assertEqual(len(tt.query_points(_WS, _CELL)), 1)
        self.assertEqual(len(tt.query_points(_WS_OTHER, _CELL)), 1)
        self.assertEqual(len(tt.query_points(_WS, "PA_OPT")), 1)
        rows = tt.query_points(_WS_OTHER, _CELL)
        self.assertEqual(rows[0]["workspace"], _WS_OTHER)

    def test_limit_keeps_most_recent_in_ascending_order(self):
        for minute in range(5):
            self._seed(f"2026-11-11T10:{minute:02d}:00")
        rows = tt.query_points(_WS, _CELL, limit=2)
        self.assertEqual([r["ts"] for r in rows],
                         ["2026-11-11T10:03:00", "2026-11-11T10:04:00"])

    def test_empty_table_returns_empty_list(self):
        self.assertEqual(tt.query_points(_WS, _CELL), [])


class TestLogDims(TrainTableCase):
    """契约 §5.3 第 3 条：log 维往返 —— 本模块不取 log10。"""

    def test_log_dim_roundtrips_unchanged(self):
        sim_id = _complete(_begin())
        tt.append_point(_payload(sim_id))
        row = tt.query_points(_WS, _CELL)[0]
        # 入表原样：log 维保留数值与标志，不做 log10（变换归编排器）。
        self.assertEqual(row["params"]["L"],
                         {"value": 0.5, "unit": None, "log": True})
        self.assertEqual(row["params"]["W"],
                         {"value": 2.0, "unit": "um", "log": False})
        # 历史矩阵保留自然值。
        X, y, meta = tt.load_history_matrix(
            [row], ["W", "L"], "gain_dB")
        self.assertEqual(len(X), 1)
        self.assertEqual(X[0], [2.0, 0.5])
        self.assertEqual(y, [-18.5])
        self.assertIsNone(meta[0]["skipped"])


class TestAtomicAppend(TrainTableCase):
    """契约 §5.3 第 3 条：原子追加 —— 模拟中断后文件仍完整 JSONL。"""

    def test_interrupted_replace_leaves_file_intact(self):
        sim_id = _complete(_begin())
        tt.append_point(_payload(sim_id, ts="2026-11-11T10:00:01"))
        tt.append_point(_payload(sim_id, ts="2026-11-11T10:00:02"))
        path = self._table_file()
        with open(path, encoding="utf-8") as stream:
            before = stream.read()

        # 模拟"临时文件已写完、os.replace 之前进程被杀"：
        # 磁盘上必须还是完整的旧文件，且不留下 .tmp 孤儿。
        with mock.patch("os.replace", side_effect=OSError("simulated kill")):
            with self.assertRaises(tt.TrainTableError):
                tt.append_point(_payload(sim_id, ts="2026-11-11T10:00:03"))
        with open(path, encoding="utf-8") as stream:
            self.assertEqual(stream.read(), before)
        rows = [json.loads(line) for line in before.splitlines() if line]
        self.assertEqual(len(rows), 2)
        tmp_leftovers = [name for name in
                         os.listdir(os.path.dirname(path))
                         if name.endswith(".tmp")]
        self.assertEqual(tmp_leftovers, [])

        # 中断之后一切照常：新点继续追加，全表仍是合法 JSONL。
        tt.append_point(_payload(sim_id, ts="2026-11-11T10:00:04"))
        with open(path, encoding="utf-8") as stream:
            lines = [json.loads(line) for line in stream if line.strip()]
        self.assertEqual(len(lines), 3)
        self.assertEqual([r["ts"] for r in lines],
                         ["2026-11-11T10:00:01", "2026-11-11T10:00:02",
                          "2026-11-11T10:00:04"])

    def test_concurrent_appends_keep_all_lines(self):
        sim_id = _complete(_begin())
        n_threads, per_thread = 4, 5
        barrier = threading.Barrier(n_threads)
        errors: list[Exception] = []

        def worker(k: int):
            try:
                barrier.wait()
                for i in range(per_thread):
                    tt.append_point(_payload(
                        sim_id,
                        params={"W": {"value": k * 10 + i, "unit": "um",
                                      "log": False},
                                 "L": {"value": 0.5, "unit": None,
                                      "log": True}}))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(k,))
                   for k in range(n_threads)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(errors, [])
        rows = tt.query_points(_WS, _CELL)
        # 20 行一条不少、point_id 全唯一、每行的 W 都在自己的档位里
        #（行内数值没有被并发写串）。
        self.assertEqual(len(rows), n_threads * per_thread)
        point_ids = {row["point_id"] for row in rows}
        self.assertEqual(len(point_ids), n_threads * per_thread)
        values = sorted(row["params"]["W"]["value"] for row in rows)
        self.assertEqual(values, sorted(k * 10 + i
                                        for k in range(n_threads)
                                        for i in range(per_thread)))


class TestLoadHistoryMatrix(TrainTableCase):
    """缺参数/缺指标的行跳过并在元数据行标 skipped 原因；失败点不喂 GP。"""

    def _row(self, *, params=None, metrics=None, objective=-1.0,
             feasible=True, point_id="p", **over):
        row = {"point_id": point_id,
               "params": params if params is not None else {
                   "W": {"value": 2.0, "unit": "um", "log": False},
                   "L": {"value": -0.3, "unit": None, "log": True}},
               "metrics": metrics if metrics is not None else
               {"gain_dB": 18.5, "nf_dB": 1.2},
               "objective": objective, "feasible": feasible}
        row.update(over)
        return row

    def test_skip_reasons_are_annotated_per_row(self):
        points = [
            self._row(point_id="ok"),                                       # 0 保留
            self._row(point_id="no_param", params={                         # 1 缺参数
                "W": {"value": 2.0, "unit": None, "log": False}}),
            self._row(point_id="bad_param", params={                        # 2 值非法
                "W": {"value": 2.0, "unit": None, "log": False},
                "L": {"value": float("nan"), "unit": None, "log": True}}),
            self._row(point_id="no_metric", metrics={"nf_dB": 1.2},         # 3 缺指标
                      objective=None),
            self._row(point_id="failed", feasible=False,                    # 4 失败点
                      failure_kind="no_dc_path"),
        ]
        X, y, meta = tt.load_history_matrix(points, ["W", "L"], "gain_dB")
        # 只有第 0 行进了矩阵。
        self.assertEqual(X, [[2.0, -0.3]])
        self.assertEqual(y, [-1.0])
        # 元数据行与输入按下标对齐，skipped 原因逐行可读。
        self.assertEqual(len(meta), 5)
        self.assertEqual([m["index"] for m in meta], [0, 1, 2, 3, 4])
        self.assertEqual([m["point_id"] for m in meta],
                         ["ok", "no_param", "bad_param", "no_metric",
                          "failed"])
        self.assertIsNone(meta[0]["skipped"])
        self.assertIn("缺参数 L", meta[1]["skipped"])
        self.assertIn("缺参数 L", meta[2]["skipped"])
        self.assertIn("缺目标值", meta[3]["skipped"])
        self.assertIn("feasible=False", meta[4]["skipped"])

    def test_objective_priority_and_metric_fallback(self):
        # objective 优先于 metrics[metric_name]。
        row = self._row(objective=-7.0)
        X, y, meta = tt.load_history_matrix([row], ["W"], "gain_dB")
        self.assertEqual(y, [-7.0])
        # 没有 objective 时回退 metrics[metric_name]。
        row = self._row(objective=None)
        X, y, meta = tt.load_history_matrix([row], ["W"], "gain_dB")
        self.assertEqual(y, [18.5])
        self.assertIsNone(meta[0]["skipped"])
        # 两者都没有 → 跳过并标原因。
        row = self._row(objective=None, metrics={"nf_dB": 1.2})
        X, y, meta = tt.load_history_matrix([row], ["W"], "gain_dB")
        self.assertEqual((X, y), ([], []))
        self.assertIn("gain_dB", meta[0]["skipped"])

    def test_param_shapes_and_bad_arguments(self):
        # 兼容编排器内存行的裸数值形状（不套 {"value": ...} 字典）。
        row = {"point_id": "bare", "params": {"W": 3.0},
               "metrics": {"gain_dB": 9.0}, "objective": None,
               "feasible": True}
        X, y, meta = tt.load_history_matrix([row], ["W"], "gain_dB")
        self.assertEqual(X, [[3.0]])
        self.assertEqual(y, [9.0])
        # 入参本身非法：如实报错，不返回半成品。
        with self.assertRaises(tt.TrainTableError):
            tt.load_history_matrix("not a list", ["W"], "gain_dB")
        with self.assertRaises(tt.TrainTableError):
            tt.load_history_matrix([self._row()], ["W", ""], "gain_dB")
        with self.assertRaises(tt.TrainTableError):
            tt.load_history_matrix([self._row()], "W", "gain_dB")


if __name__ == "__main__":
    unittest.main(verbosity=2)
