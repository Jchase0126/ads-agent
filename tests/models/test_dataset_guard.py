"""数据集完整性：run_python 的破坏性写入拦截 + 读失败的可诊断回退。

2026-11-05 事故复盘（真实发生过）：模型在 run_python 里对一份正常的
96768 字节 ``.ds`` 调了 ``keysight.ads.dataset.create_dataset(同一路径)``。
该 API 不检查目标是否存在、也不 os.remove，直接把既有文件头覆盖掉 ——
文件当场截成 82432 字节，之后 dataset.open() 只会抛

    RuntimeError: Failed to create a new local control file for "...":
    The header of the VM file is dirty.  It is possible the file was not
    saved properly.

原始数据不可恢复。本文件锁住三件事：

1. ``dataset_write_guard`` 能静态认出会就地破坏 .ds 的写法，并放行只读脚本；
2. ``run_python`` 被拦时**一行代码都不跑**（副作用为零），显式放行时先备份；
3. ``read_traces`` / ``read_dataset`` 打开失败返回结构化错误（原文 + 诊断 +
   同目录可用的 ``*.csv`` 旁路），并且 ``read_traces`` 自己会落盘 CSV。

全部用 fake ``keysight.ads.dataset`` 注入，不需要 ADS 实机。
"""

import os
import sys
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "addon", "ads_agent"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from _harness import contains, eq, not_contains, ok, run  # noqa: E402
import ads_ops  # noqa: E402

_DIRTY_MSG = (
    'Failed to create a new local control file for "D:/x/a.ds": '
    "The header of the VM file is dirty.  It is possible the file was not "
    "saved properly."
)


def _tmpdir(prefix="ds_guard_"):
    return tempfile.mkdtemp(prefix=prefix)


def _kinds(code):
    return [v["kind"] for v in ads_ops.dataset_write_guard(code)["violations"]]


# ---------------------------------------------------------------------------
# 1. 静态拦截：认识破坏性写法
# ---------------------------------------------------------------------------

def test_guard_flags_create_dataset():
    """create_dataset 是本次事故的直接凶手，必须拦。"""
    eq(_kinds("import keysight.ads.dataset as kds\n"
              "kds.create_dataset('sim/a.ds')"), ["create_dataset"])
    eq(_kinds("from keysight.ads.dataset import create_dataset\n"
              "create_dataset(p)"), ["create_dataset"])


def test_guard_flags_write_modes_on_dataset():
    """写模式打开 .ds（就地改写文件头）要拦。"""
    eq(_kinds("kds.open('a.ds', 'w')"), ["open_write"])
    eq(_kinds("kds.open('a.ds', mode='a')"), ["open_write"])
    eq(_kinds("d = kds.open('a.ds', 'r+b')"), ["open_write"])


def test_guard_flags_plain_open_and_pathlib():
    """open()/pathlib 走原生文件句柄，同样能把 .ds 写坏。"""
    eq(_kinds("open('a.ds', 'wb')"), ["open_write"])
    eq(_kinds("f = open('a.ds', mode='wb')"), ["open_write"])
    eq(_kinds("from pathlib import Path\nPath('a.ds').open('w')"), ["open_write"])


def test_guard_flags_remove_and_rmtree():
    """删除/移动 .ds 等于整份结果丢失，也要拦。"""
    eq(_kinds("import os\nos.remove('a.ds')"), ["remove"])
    eq(_kinds("import os\nds_path = 'a.ds'\nos.unlink(ds_path)"), ["remove"])
    eq(_kinds("import shutil\nshutil.rmtree('sim_out')"), ["rmtree"])
    eq(_kinds("import os\nos.rename('a.ds', 'b.ds')"), ["remove"])


def test_guard_flags_read_write_open():
    eq(_kinds("kds.open_dataset_for_read_write('a.ds')"), ["read_write"])


def test_guard_flags_indirect_write_entry_points():
    """不叫 open 的写入口同样能毁数据：copy2 / Path.write_bytes / os.open / np.save。"""
    eq(_kinds("import shutil\nshutil.copy2('other.bin', 'a.ds')"), ["copy_over"])
    eq(_kinds("from pathlib import Path\nPath('a.ds').write_bytes(b'x')"),
       ["write_file"])
    eq(_kinds("import numpy as np\nnp.save('a.ds', arr)"), ["write_file"])
    eq(_kinds("import os\nos.open('a.ds', os.O_WRONLY | os.O_TRUNC)"),
       ["open_write"])
    eq(_kinds("import io\nio.FileIO('a.ds', 'w').write(b'x')"), ["open_write"])


def test_guard_flags_dynamic_dispatch_of_the_killer():
    """getattr / exec 藏起来的 create_dataset 也要认（按文本保守判定）。"""
    eq(_kinds("import keysight.ads.dataset as kds\n"
              "getattr(kds, 'create_dataset')('a.ds')"), ["getattr_dynamic"])
    eq(_kinds("exec(\"import keysight.ads.dataset as kds; "
              "kds.create_dataset(p)\")"), ["exec_string"])


def test_guard_flags_mode_from_variable_on_dataset_module():
    """mode 来自变量、又确实是 dataset.open：无法确认只读，保守拒绝。"""
    eq(_kinds("import keysight.ads.dataset as kds\nkds.open('a.ds', mode_var)"),
       ["open_mode_unknown"])


def test_guard_reads_only_scripts_pass():
    """正常只读取数脚本一个都不能拦（否则工具就没法用了）。"""
    safe = [
        "import keysight.ads.dataset as kds\n"
        "d = kds.open('a.ds')\nprint(d.keys())",
        "d = kds.open('a.ds', 'r')\nb = d['SP1.SP']\n"
        "df = b.to_dataframe().reset_index()",
        "import numpy as np\nnp.save('/tmp/x.npy', arr)",
        "open('notes.txt', 'w').write('hello')",     # 非 .ds 文件必须放行
        "import json\nprint(json.dumps(ls()))",
    ]
    for code in safe:
        eq(ads_ops.dataset_write_guard(code)["violations"], [], f"不应拦: {code}")


def test_guard_syntax_error_falls_back_to_text_scan():
    """语法错误的脚本本来就进不了 exec，但仍按最保守方式报出来。"""
    result = ads_ops.dataset_write_guard("kds.create_dataset('a.ds'")
    eq(result["parsed"], False, "语法错误时应标记未解析")
    ok(result["violations"], "语法错误也要认出高危写法")
    contains(result["fallback"], "SyntaxError")


def test_guard_reports_line_and_fix():
    """拦截结果要能直接照做：行号 + 为什么 + 正确写法。"""
    result = ads_ops.dataset_write_guard(
        "x = 1\nimport keysight.ads.dataset as kds\nkds.create_dataset('a.ds')\n")
    entry = result["violations"][0]
    eq(entry["line"], 3)
    contains(entry["why"], "覆盖")
    contains(entry["fix"], "新路径")


# ---------------------------------------------------------------------------
# 2. run_python：默认拒绝 + 零副作用 + 显式放行才备份
# ---------------------------------------------------------------------------

def _with_empty_env(fn):
    """run_python 需要 ADS 的 de 模块；纯逻辑测试里用空环境替代。"""
    previous = ads_ops._python_env
    ads_ops._python_env = lambda: {}
    try:
        return fn()
    finally:
        ads_ops._python_env = previous


def test_run_python_blocks_and_touches_nothing():
    """被拦时脚本一个字节都不跑：目标 .ds 与标记文件都不得被动。"""
    folder = _tmpdir()
    ds = os.path.join(folder, "keep.ds")
    with open(ds, "wb") as fh:
        fh.write(b"original-dataset-bytes")
    before = open(ds, "rb").read()
    marker = os.path.join(folder, "ran.txt")

    code = (f"import os\nopen({marker!r}, 'w').write('x')\n"
            f"os.remove({ds!r})\n")

    def _run():
        return ads_ops.run_python({"code": code})

    result = _with_empty_env(_run)
    eq(result["ok"], False, "被拦必须如实报失败")
    eq(result.get("blocked"), "dataset_write_guard")
    ok(result.get("error"), "必须给出错误说明，否则上层会当成脚本自身失败")
    contains(result["error"], "数据集写入拦截")
    contains(result["error"], "The header of the VM file is dirty")
    eq(len(result["violations"]), 1)
    eq(os.path.exists(marker), False, "被拦时不得执行任何用户代码（副作用为零）")
    eq(os.path.exists(ds), True, "被拦时目标 .ds 必须原封不动")
    eq(open(ds, "rb").read(), before, "内容不得变化")


def test_run_python_allows_read_only_script():
    """只读脚本必须照常跑（拦截不能把逃生舱整个堵死）。"""
    def _run():
        return ads_ops.run_python({"code": "print(6 * 7)"})

    result = _with_empty_env(_run)
    eq(result["ok"], True)
    contains(result["stdout"], "42")


def test_run_python_explicit_allow_backs_up_first():
    """显式 allow_dataset_overwrite=True 才放行，且执行前先备份原文件。"""
    folder = _tmpdir()
    ds = os.path.join(folder, "victim.ds")
    with open(ds, "wb") as fh:
        fh.write(b"original-dataset-bytes")

    code = f"open({ds!r}, 'wb').write(b'short')"

    def _run():
        return ads_ops.run_python({"code": code, "allow_dataset_overwrite": True})

    result = _with_empty_env(_run)
    eq(result["ok"], True, "显式放行后应真的执行")
    backups = result.get("dataset_backups") or []
    eq(len(backups), 1, "放行前必须留一份备份")
    eq(backups[0]["path"], os.path.abspath(ds))
    backup = backups[0]["backup"]
    eq(os.path.isfile(backup), True)
    eq(open(backup, "rb").read(), b"original-dataset-bytes", "备份应是覆盖前的内容")
    eq(open(ds, "rb").read(), b"short", "放行后脚本确实写了（证明 gate 没拦）")
    contains(result["stdout"], "数据集备份")


def test_run_python_allow_does_not_skip_other_guards():
    """放行参数只影响"这一次"，备份失败要如实报，不能静默。"""
    folder = _tmpdir()
    ds = os.path.join(folder, "missing.ds")   # 不存在：不产生备份，也不报假备份
    code = f"open({ds!r}, 'wb').write(b'x')"

    def _run():
        return ads_ops.run_python({"code": code, "allow_dataset_overwrite": True})

    result = _with_empty_env(_run)
    eq(result["ok"], True)
    eq(result.get("dataset_backups"), None, "没有可备份的文件就不要伪造备份记录")


# ---------------------------------------------------------------------------
# 3. read_traces / read_dataset：结构化错误 + CSV 旁路
# ---------------------------------------------------------------------------

class _Series:
    attrs = {"unit": "GHz"}
    dtype = None

    def __init__(self, values):
        self._values = list(values)

    def tolist(self):
        return list(self._values)

    def __len__(self):
        return len(self._values)

    def min(self):
        return min(self._values)

    def max(self):
        return max(self._values)

    def iloc(self, i):
        return self._values[i]


class _Frame:
    columns = ["freq", "S[2,1]"]

    def reset_index(self):
        return self

    def __getitem__(self, key):
        return _Series([1e9, 2e9, 3e9] if key == "freq" else [0.1, 0.2, 0.3])


class _Block:
    def to_dataframe(self):
        return _Frame()


class _Dataset:
    def keys(self):
        return ["SP1.SP"]

    def __getitem__(self, key):
        return _Block()


class _EmptyDataset:
    """被 create_dataset 覆盖后的真实形态：打得开，但一个数据块都没有。"""

    def keys(self):
        return []


class _FakeDatasetModule:
    """把 fake keysight.ads.dataset 放进 sys.modules，退出时严格还原。"""

    def __init__(self, open_fn):
        self._open = open_fn

    def __enter__(self):
        names = ("keysight", "keysight.ads", "keysight.ads.dataset")
        self._previous = {name: sys.modules.get(name) for name in names}
        pkg = types.ModuleType("keysight")
        pkg.__path__ = []
        ads = types.ModuleType("keysight.ads")
        ads.__path__ = []
        dataset = types.ModuleType("keysight.ads.dataset")
        dataset.open = self._open
        pkg.ads = ads
        ads.dataset = dataset
        sys.modules.update(zip(names, (pkg, ads, dataset)))
        return dataset

    def __exit__(self, *exc):
        for name, old in self._previous.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old
        return False


def _fake_ds_file(folder, name="sim.ds"):
    path = os.path.join(folder, name)
    with open(path, "wb") as fh:
        fh.write(b"fake dataset bytes")
    return path


def test_read_traces_writes_csv_sidecar():
    """read_traces 必须把完整曲线落盘到 .ds 同目录（数据集毁了还能取数）。"""
    folder = _tmpdir()
    path = _fake_ds_file(folder)
    with _FakeDatasetModule(lambda _p: _Dataset()):
        out = ads_ops.read_traces({"path": path, "expressions": ["S(2,1)"]})
    entry = out["traces"]["S(2,1)"]
    csv_path = entry["csv_path"]
    eq(os.path.dirname(os.path.abspath(csv_path)), os.path.abspath(folder))
    ok(os.path.basename(csv_path).startswith("S_2_1_"), "文件名应按表达式清洗")
    eq(os.path.isfile(csv_path), True)
    lines = open(csv_path, encoding="utf-8").read().strip().splitlines()
    eq(len(lines) - 1, 3, "数据行数应等于点数")
    contains(lines[0], "freq")
    contains(lines[0], "GHz")
    eq(entry["csv_rows"], 3)


def test_read_traces_csv_keeps_full_points_before_downsample():
    """降采样只影响返回值；CSV 里必须是完整点数（否则旁路就没意义）。"""
    folder = _tmpdir()
    path = _fake_ds_file(folder)
    with _FakeDatasetModule(lambda _p: _Dataset()):
        out = ads_ops.read_traces({"path": path, "expressions": ["S(2,1)"],
                                   "max_points": 2})
    entry = out["traces"]["S(2,1)"]
    eq(entry["truncated"], True)
    eq(entry["n_points"], 3)
    eq(entry["csv_rows"], 3, "CSV 要存完整曲线，不是降采样后的两点")
    contains(entry["note"], "csv_path")


def test_read_traces_open_failure_is_structured():
    """打开失败不再是裸 RuntimeError：原文 + 诊断 + 同目录 CSV 旁路。"""
    folder = _tmpdir()
    path = _fake_ds_file(folder, "broken.ds")
    with open(path, "wb") as fh:
        fh.write(b"x" * 82432)
    sidecar = os.path.join(folder, "SP1.SP.S_2_1_.csv")
    with open(sidecar, "w", encoding="utf-8") as fh:
        fh.write('"freq","S[2,1]"\n1e9,0.1\n')

    def _boom(_p):
        raise RuntimeError(_DIRTY_MSG)

    with _FakeDatasetModule(_boom):
        out = ads_ops.read_traces({"path": path, "expressions": ["S(2,1)"]})

    eq(out.get("ok"), False)
    eq(out.get("reason"), "dataset_open_failed")
    contains(out["error"], "The header of the VM file is dirty")
    contains(out["diagnosis"], "未闭合")
    contains(out["hint"], sidecar.rsplit(os.sep, 1)[-1])
    eq(out["file"]["size"], 82432)
    ok(out["file"].get("md5"), "应给出损坏文件的 md5，便于比对")
    eq(out["recoverable"], False, "不能骗人说原 .ds 还能救回来")
    paths = [c["path"] for c in out["sidecars"]["csv"]]
    eq(paths, [sidecar])


def test_read_dataset_open_failure_is_structured():
    folder = _tmpdir()
    path = _fake_ds_file(folder, "broken.ds")

    def _boom(_p):
        raise RuntimeError(_DIRTY_MSG)

    with _FakeDatasetModule(_boom):
        out = ads_ops.read_dataset({"path": path, "expressions": ["SP1.SP"]})

    eq(out.get("ok"), False)
    eq(out.get("reason"), "dataset_open_failed")
    contains(out["error"], "dirty")
    contains(out["hint"], "CSV")
    eq(out["sidecars"]["scanned_dir"], os.path.abspath(folder))


def test_empty_dataset_is_reported_as_damaged():
    """实测：被 create_dataset 覆盖的 .ds **不抛错**，只是 keys()==[]。

    这种"打得开但是空的"最容易被当成"本来就没数据"，所以必须同样结构化报错。
    """
    folder = _tmpdir()
    path = _fake_ds_file(folder, "empty.ds")
    with _FakeDatasetModule(lambda _p: _EmptyDataset()):
        traces = ads_ops.read_traces({"path": path, "expressions": ["S(2,1)"]})
        dataset_out = ads_ops.read_dataset({"path": path, "expressions": ["SP1.SP"]})

    for out in (traces, dataset_out):
        eq(out.get("ok"), False, "空数据集不能静默返回空结果")
        eq(out.get("reason"), "dataset_empty")
        contains(out["diagnosis"], "0 个数据块")
        contains(out["hint"], "CSV")
        eq(out["recoverable"], False)
    eq(traces.get("traces"), None, "不能既报错又给一个空 traces 让人误会")


def test_read_dataset_missing_path_reports_no_file():
    folder = _tmpdir()
    path = os.path.join(folder, "never_written.ds")

    def _boom(_p):
        raise RuntimeError(_DIRTY_MSG)

    with _FakeDatasetModule(_boom):
        out = ads_ops.read_dataset({"path": path, "expressions": ["SP1.SP"]})
    eq(out["file"]["exists"], False)
    contains(out["diagnosis"], "不存在")


if __name__ == "__main__":
    # 必须守住这个判断：模块级裸调 run() 会在 pytest **收集期**就 SystemExit，
    # 整个 `pytest tests` 变成 INTERNALERROR，其它用例一个都跑不到
    # （2026-11-05 由 dds-display 发现，当时挡住了契约 V1 的"pytest 全绿"）。
    raise SystemExit(run(globals()))
