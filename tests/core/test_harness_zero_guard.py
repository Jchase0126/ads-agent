"""测试运行器守卫：没有收集到用例时必须失败（零执行不算通过）；
跳过策略 —— 未打标记的跳过一律判失败，只有被环境变量显式点名、且
``needs=`` 对得上号的预期跳过才放行（放行也照样写明"未验证"）；
配置隔离 —— 导入骨架即把配置文件钉进隔离数据目录，任何测试都不会回退去
读写仓库根那份旧 config.ini。

子进程类用例都在子进程里跑一段最小的测试文件：``run()`` 的返回值就是
进程退出码，这才是 tests/run_tests.py 与 CI 实际看到的东西。
"""

import contextlib
import io
import os
import subprocess
import sys
import tempfile

TESTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, TESTS_DIR)
from _harness import eq, contains, run  # noqa: E402

_SKIP_PROBE = '''
from _harness import run, skip, eq

def test_ok():
    eq(1, 1)

def test_needs_ads():
    skip("本机没有 ADS", needs="ads")
'''

_SKIP_PROBE_WITH_UNTAGGED = _SKIP_PROBE + '''
def test_untagged_dependency():
    skip("缺 numpy")
'''


def _run_probe(source: str, expect_skip: str | None, extra_path: str = "") -> tuple:
    """子进程里跑一段用 _harness.run 的测试文件 → (退出码, 输出)。"""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "skip_probe_test.py")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(source + '\n\nif __name__ == "__main__":\n'
                              '    raise SystemExit(run(globals(), "跳过策略探针"))\n')
        env = dict(os.environ)
        env.pop("ADS_AGENT_TEST_EXPECT_SKIP", None)   # 不继承外层的声明
        # 也不继承外层骨架已经设好的隔离变量：子进程要自己重新隔离一遍
        for key in ("ADS_AGENT_DATA_DIR", "ADS_AGENT_CONFIG"):
            env.pop(key, None)
        if expect_skip is not None:
            env["ADS_AGENT_TEST_EXPECT_SKIP"] = expect_skip
        env["PYTHONPATH"] = TESTS_DIR + (os.pathsep + extra_path if extra_path else "")
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        proc = subprocess.run([sys.executable, path], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", env=env, timeout=120)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def test_zero_collected_tests_fail():
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = run({"not_a_test": lambda: None}, title="零执行守卫")
    eq(code, 1, "没有 test_* 函数必须返回失败")
    contains(output.getvalue(), "零执行不通过")


def test_tagged_skip_still_fails_without_declaration():
    code, out = _run_probe(_SKIP_PROBE, expect_skip=None)
    eq(code, 1, "开发机口径不变：没声明就必须判失败")
    contains(out, "跳过 1 项未验证")
    contains(out, "有跳过不等于完整验收通过")


def test_declared_skip_passes_but_is_still_reported():
    code, out = _run_probe(_SKIP_PROBE, expect_skip="ads")
    eq(code, 0, "被点名且 needs 对得上的预期跳过应放行")
    contains(out, "已声明预期")
    contains(out, "跳过 1 项未验证")          # 放行不等于计入通过
    contains(out, "不计入通过")


def test_declaration_does_not_cover_other_kinds():
    code, _out = _run_probe(_SKIP_PROBE, expect_skip="something-else")
    eq(code, 1, "点名的类别与 needs 不符 → 仍判失败")


def test_declaration_does_not_cover_untagged_skips():
    code, out = _run_probe(_SKIP_PROBE_WITH_UNTAGGED, expect_skip="ads")
    eq(code, 1, "声明只放行打了该标记的跳过；缺 numpy 之类照旧判失败")
    contains(out, "跳过 2 项未验证")
    contains(out, "有跳过不等于完整验收通过")


_CONFIG_PROBE = '''
import os
from _harness import run, eq
import paths

def test_config_is_pinned_into_isolated_data_dir():
    cfg = os.environ.get("ADS_AGENT_CONFIG") or ""
    data = os.environ.get("ADS_AGENT_DATA_DIR") or ""
    eq(os.path.normcase(os.path.dirname(cfg)), os.path.normcase(data),
       "ADS_AGENT_CONFIG 必须钉在隔离数据目录里")
    # 用例中途换数据根是常事（各写各的临时目录，里面没有 config.ini）；
    # 这时 config_path() 也不得回退到仓库根那份旧 config.ini。
    os.environ["ADS_AGENT_DATA_DIR"] = os.path.join(data, "别的数据根")
    eq(os.path.normcase(os.path.dirname(paths.config_path())), os.path.normcase(data),
       "config_path() 回退到了隔离目录之外")
'''


def test_config_file_is_pinned_into_isolated_data_dir():
    """2026-12-02 回归：库根曾经仓库根旧 config.ini 在测试进程之间串掉。"""
    code, out = _run_probe(_CONFIG_PROBE, expect_skip=None, extra_path=os.path.join(TESTS_DIR, "..", "backend"))
    eq(code, 0, f"配置必须随数据根一起隔离；子进程输出：\\n{out[-600:]}")


if __name__ == "__main__":
    raise SystemExit(run(globals(), "测试运行器守卫"))
