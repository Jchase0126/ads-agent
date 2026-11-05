# -*- coding: utf-8 -*-
"""DDS 数据展示生成 —— 子进程 runner（接口契约 §4）。

职责边界：本模块**不 import keysight、不直接操作 DDS**。它只负责

1. 找到 ADS 自带的解释器（``<root>\\tools\\python\\python.exe``）；
2. 设好 ``HPEESOF_DIR`` / ``PYTHONPATH`` / ``ADS_DDS_TEMPLATE_DIR``，把
   ``dds_display.py`` 拉进独立子进程（崩溃隔离、可超时、可取消）；
3. 从 ``result.json`` 收回结果，从不解析 stdout/stderr —— DDS 会往
   stdout/stderr 打大量噪音（见 :func:`filter_dds_noise`），文件才是可靠信道。

为什么必须放子进程（设计 §3.3）：DDS automation 与 ADS 主线程共用进程时会卡住
界面；独立解释器 + CREATE_NO_WINDOW 是仓库既有范式（backend/compute_manager.py）。

对外契约：除编程错误外**不抛异常**，所有故障都转成
``{"ok": False, "reason": "<中文人话>"}``，面板/对话层可直接展示。
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading

#: Windows CREATE_NO_WINDOW（与 backend/compute_manager.py 的取值一致）
_CREATE_NO_WINDOW = 0x08000000
#: cancel_event 有界轮询步长（秒）——不引入新依赖，也不忙等
_CANCEL_POLL_S = 0.1
#: 默认超时（契约 §4.1）
_DEFAULT_TIMEOUT_S = 180.0
#: 结果文件里 ok=false 却没给 reason 时的兜底（绝不给用户看空字符串）
_DEFAULT_FAIL_REASON = "生成失败（渲染器未给出具体原因）"

#: 被拉起的渲染脚本；测试可 monkeypatch 本模块属性指向假脚本
DISPLAY_SCRIPT = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "dds_display.py")

#: 常见安装根（契约 §4.2 第 3 级；存在 tools/python/python.exe 才算命中）。
#: 这里**绝不能写死盘符**：发布包有"禁止本机硬编码路径"的闸门
#: （tests/test_packaging.py::test_no_hardcoded_machine_paths），而且用户的 ADS
#: 可能装在任意盘。改成"盘符 × 常见布局 × 近若干年版本目录"动态拼。
_ADS_VERSION_YEARS = (2028, 2027, 2026, 2025)
_ADS_LAYOUT_TEMPLATES = (
    "ADS{year}",
    os.path.join("Programfile", "ADS{year}"),
    os.path.join("Program Files", "Keysight", "ADS{year}"),
    os.path.join("Program Files (x86)", "Keysight", "ADS{year}"),
)


def _common_ads_roots() -> list:
    """按盘符推导常见安装根；不依赖任何本机字面量路径。

    只探测实际存在的盘，26 × 4 × 4 次 ``isdir`` 在本机是毫秒级，
    比"猜一个盘"更稳，也不会在别的机器上直接失效。
    """
    roots = []
    for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        drive = f"{letter}:\\"
        try:
            if not os.path.exists(drive):
                continue
        except OSError:
            continue
        for year in _ADS_VERSION_YEARS:
            for template in _ADS_LAYOUT_TEMPLATES:
                roots.append(os.path.join(drive, template.format(year=year)))
    return roots

#: 已知 DDS 噪音（契约 §4.4）：只影响日志，不影响判定
_NOISE_PATTERNS = (
    re.compile(r"The DDS file failed to load correctly:"),
    re.compile(r'Unable to find ".*?", resorting to ".*?" as the default dataset\.'),
    re.compile(r"ERROR: Failed to change default dataset directory\."),
    re.compile(r"QThreadStorage: entry \d+ destroyed before end of thread"),
)


class DdsRunnerError(RuntimeError):
    """runner 内部可预期的失败（调用方看到的是人话 reason，不是本异常）。"""


# ---------------------------------------------------------------------------
# 噪音过滤（契约 §4.4）
# ---------------------------------------------------------------------------

def filter_dds_noise(text: str) -> str:
    """滤掉 DDS 的已知噪音行，保留其余内容（供写日志用，不参与判定）。"""
    if not text:
        return ""
    kept = [line for line in str(text).splitlines()
            if not any(pattern.search(line) for pattern in _NOISE_PATTERNS)]
    return "\n".join(kept)


def _last_human_line(text: str) -> str:
    """从（已过滤噪音的）输出里摘最后一条非空行，作为给用户看的细节。"""
    for line in reversed(filter_dds_noise(text or "").splitlines()):
        line = line.strip()
        if line:
            return line[:300]
    return ""


# ---------------------------------------------------------------------------
# ADS 安装探测（契约 §4.2）
# ---------------------------------------------------------------------------

def _install_at(root) -> dict | None:
    """规范化安装根并校验自带解释器存在；任何异常一律 None。"""
    if not root:
        return None
    try:
        text = str(root).strip().strip('"').strip("'")
        if not text:
            return None
        text = os.path.expandvars(os.path.expanduser(text))
        root_path = os.path.normpath(text)
        python = os.path.join(root_path, "tools", "python", "python.exe")
        if not os.path.isfile(python):
            return None
        return {
            "root": root_path,
            "python": python,
            "packages": os.path.join(root_path, "tools", "python", "packages"),
        }
    except (OSError, TypeError, ValueError):
        return None


def _env_install() -> dict | None:
    """第 1 级：环境变量 HPEESOF_DIR。"""
    try:
        return _install_at(os.environ.get("HPEESOF_DIR"))
    except (OSError, TypeError, ValueError):
        return None


def _version_key(name):
    """把注册表版本子键名（"6.50"）转成可排序元组；非版本名排最后。"""
    try:
        return tuple(int(piece) for piece in str(name).split("."))
    except (TypeError, ValueError):
        return ()


def _query_value(winreg, key, name):
    try:
        value, _kind = winreg.QueryValueEx(key, name)
    except OSError:
        return None
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _registry_root_in_key(winreg, parent, sub_path):
    """在 ``<parent>\\<sub_path>`` 里找一个安装根值（HPEESOF_DIR 等）。"""
    try:
        key = winreg.OpenKey(parent, sub_path, 0, winreg.KEY_READ)
    except OSError:
        return None
    try:
        for value_name in ("HPEESOF_DIR", "InstallDir", "Root"):
            root = _query_value(winreg, key, value_name)
            if root:
                return root
        return None
    finally:
        try:
            winreg.CloseKey(key)
        except OSError:
            pass


def _registry_install_in_hive(winreg, hive, view):
    """扫一个 hive/view 下的 ``SOFTWARE\\Keysight\\ADS``（版本子键取最新）。"""
    base_path = r"SOFTWARE\Keysight\ADS"
    try:
        key = winreg.OpenKey(hive, base_path, 0, winreg.KEY_READ | view)
    except OSError:
        return None
    try:
        versions = []
        try:
            sub_count = winreg.QueryInfoKey(key)[0]
        except OSError:
            sub_count = 0
        for index in range(sub_count):
            try:
                versions.append(winreg.EnumKey(key, index))
            except OSError:
                break
        # 版本号倒序：优先最新安装（本机 6.50=ADS2027 排在 5.52=ADS2022 之前）
        versions.sort(key=_version_key, reverse=True)
        for version in versions:
            for sub_path in (version + r"\eeenv", version):
                root = _registry_root_in_key(winreg, key, sub_path)
                install = _install_at(root)
                if install:
                    return install
        for value_name in ("HPEESOF_DIR", "InstallDir", "Root"):
            root = _query_value(winreg, key, value_name)
            install = _install_at(root)
            if install:
                return install
        return None
    finally:
        try:
            winreg.CloseKey(key)
        except OSError:
            pass


def _registry_install() -> dict | None:
    """第 2 级：winreg 查 HKLM/HKCU 的 Keysight\\ADS；失败静默（非 Windows 直接跳过）。"""
    try:
        import winreg  # noqa: PLC0415 - 仅 Windows 有；Windows 外 import 本模块不受影响
    except ImportError:
        return None
    views = [getattr(winreg, name, 0)
             for name in ("KEY_WOW64_64KEY", "KEY_WOW64_32KEY")]
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for view in dict.fromkeys(views):   # 去重且保持顺序（64 位优先）
            try:
                install = _registry_install_in_hive(winreg, hive, view)
            except OSError:
                install = None
            if install:
                return install
    return None


def find_ads_install() -> dict | None:
    """按「环境变量 → 注册表 → 常见路径」三级探测 ADS 安装。

    返回 ``{"root": ..., "python": ..., "packages": ...}``；找不到返回 None。
    **绝不抛异常**：任何一级出错都跳到下一级。
    """
    try:
        install = _env_install()
    except Exception:  # noqa: BLE001 - 契约：探测绝不外抛
        install = None
    if install:
        return install

    try:
        install = _registry_install()
    except Exception:  # noqa: BLE001
        install = None
    if install:
        return install

    for root in _common_ads_roots():
        try:
            install = _install_at(root)
        except Exception:  # noqa: BLE001
            install = None
        if install:
            return install
    return None


# ---------------------------------------------------------------------------
# 子进程环境
# ---------------------------------------------------------------------------

def _build_env(install: dict) -> dict:
    """构造子进程环境：HPEESOF_DIR / PYTHONPATH（追加）/ ADS_DDS_TEMPLATE_DIR。"""
    env = os.environ.copy()
    root = install["root"]
    env["HPEESOF_DIR"] = root

    packages = install.get("packages") or os.path.join(
        root, "tools", "python", "packages")
    previous = env.get("PYTHONPATH") or ""
    parts = [part for part in previous.split(os.pathsep) if part]
    if packages not in parts:
        parts.insert(0, packages)   # 追加而非覆盖：原有 PYTHONPATH 全部保留
    env["PYTHONPATH"] = os.pathsep.join(parts)

    # dds_display.py 用这个变量解析模板目录（契约 §3.2 第 5 步）
    env["ADS_DDS_TEMPLATE_DIR"] = os.path.join(root, "circuit", "templates")
    return env


# ---------------------------------------------------------------------------
# 结果文件
# ---------------------------------------------------------------------------

def _fill_result_defaults(data: dict) -> dict:
    """补齐契约 §2 的固定字段（缺失字段不得让面板 KeyError）。"""
    result = dict(data)
    for key in ("notes", "degraded", "markers"):
        if not isinstance(result.get(key), list):
            result[key] = []
    if "ok" not in result:
        result["ok"] = False
    result["ok"] = bool(result["ok"])
    reason = result.get("reason")
    if result["ok"]:
        if not isinstance(reason, str):
            result["reason"] = ""
    elif not isinstance(reason, str) or not reason.strip():
        result["reason"] = _DEFAULT_FAIL_REASON
    return result


def _load_result(path: str):
    """返回 ``(result_dict | None, 失败说明)``；只认文件，绝不解析 stdout。"""
    if not os.path.isfile(path):
        return None, "渲染子进程没有产出 result.json"
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        return None, f"result.json 无法解析（{type(exc).__name__}）"
    if not isinstance(data, dict):
        return None, "result.json 顶层不是 JSON 对象"
    return _fill_result_defaults(data), ""


def _write_debug_log(tmpdir, cmd, returncode, stdout, stderr) -> None:
    """失败且保留临时目录时写 runner.log，方便排查（噪音先滤掉）。"""
    try:
        path = os.path.join(tmpdir, "runner.log")
        with open(path, "w", encoding="utf-8", errors="replace") as handle:
            handle.write("cmd: %s\n" % " ".join(str(part) for part in cmd))
            handle.write("returncode: %r\n" % (returncode,))
            handle.write("--- stdout ---\n%s\n" % filter_dds_noise(stdout or ""))
            handle.write("--- stderr ---\n%s\n" % filter_dds_noise(stderr or ""))
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 超时 / 取消
# ---------------------------------------------------------------------------

def _normalize_timeout(value):
    """把 timeout_s 规整成正浮点数；None 表示不限时。"""
    if value is None:
        return None
    try:
        timeout = float(value)
    except (TypeError, ValueError):
        return _DEFAULT_TIMEOUT_S
    if not math.isfinite(timeout) or timeout <= 0:
        return _DEFAULT_TIMEOUT_S
    return timeout


def _is_cancelled(cancel_event) -> bool:
    if cancel_event is None:
        return False
    try:
        return bool(cancel_event.is_set())
    except AttributeError:
        return False


def _defer_cleanup(worker: threading.Thread, directory: str) -> None:
    """取消后立即返回：后台等子进程收尾再删临时目录，避免留下半截目录。"""
    def _cleanup():
        try:
            worker.join()
        except Exception:  # noqa: BLE001 - 清理线程绝不外抛
            pass
        shutil.rmtree(directory, ignore_errors=True)

    try:
        threading.Thread(target=_cleanup, name="dds-display-cleanup",
                         daemon=True).start()
    except Exception:  # noqa: BLE001
        pass


def _run_child(cmd, env, timeout, cancel_event):
    """拉起渲染子进程。

    无 cancel_event 时直接用契约指定的 ``subprocess.run``；有 cancel_event 时把
    ``run`` 放进后台线程、主线程有界轮询 ``is_set()`` 以便尽快返回（cancel 路径
    拿不到 pid，子进程由 ``run`` 自己的超时负责回收；超时仍由 ``run`` 杀直接子进程）。
    """
    creationflags = _CREATE_NO_WINDOW if sys.platform == "win32" else 0
    kwargs = dict(capture_output=True, text=True, timeout=timeout,
                  creationflags=creationflags)

    if cancel_event is None:
        return subprocess.run(cmd, env=env, **kwargs), None

    box = {}
    done = threading.Event()

    def _worker():
        try:
            box["proc"] = subprocess.run(cmd, env=env, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - 交给主线程重新抛出/转人话
            box["error"] = exc
        finally:
            done.set()

    worker = threading.Thread(target=_worker, name="dds-display", daemon=True)
    worker.start()
    while not done.wait(_CANCEL_POLL_S):
        if _is_cancelled(cancel_event):
            return None, worker
    if "error" in box:
        raise box["error"]
    return box["proc"], worker


# ---------------------------------------------------------------------------
# run_display（契约 §4.3）
# ---------------------------------------------------------------------------

def run_display(spec: dict, *, timeout_s: float = 180.0,
                cancel_event=None) -> dict:
    """在子进程里跑 ``dds_display.py`` 生成 .dds，返回契约 §2 的结果 dict。

    参数
    ----
    spec : dict
        DisplaySpec（契约 §1）。原样序列化后交给渲染器，runner 不做规范化。
    timeout_s : float
        子进程超时（秒）；None 表示不限时。
    cancel_event : threading.Event 风格（有 ``is_set()``）
        置位后尽快返回 ``{"ok": False, "reason": "已取消"}``。

    本函数不抛异常（除编程错误 / KeyboardInterrupt）。
    """
    timeout = _normalize_timeout(timeout_s)
    tmpdir = None
    keep_tmp = False
    install = None
    cmd = []
    try:
        if _is_cancelled(cancel_event):
            return {"ok": False, "reason": "已取消"}

        # 先探测安装再建临时目录：找不到 ADS 时绝不留下垃圾目录。
        try:
            install = find_ads_install()
        except Exception:  # noqa: BLE001 - find_ads_install 理论上不抛，双保险
            install = None
        if not install:
            return {
                "ok": False,
                "reason": ("未找到 ADS 安装（HPEESOF_DIR / 注册表 / 常见路径均未命中），"
                           "无法生成数据展示"),
            }

        tmpdir = tempfile.mkdtemp(prefix="ads_dds_")
        spec_path = os.path.join(tmpdir, "spec.json")
        result_path = os.path.join(tmpdir, "result.json")
        try:
            with open(spec_path, "w", encoding="utf-8") as handle:
                json.dump(spec, handle, ensure_ascii=False, indent=2)
        except (TypeError, ValueError) as exc:
            raise DdsRunnerError(f"规格无法序列化为 JSON：{exc}") from exc

        env = _build_env(install)
        cmd = [install["python"], DISPLAY_SCRIPT,
               "--spec", spec_path, "--result", result_path]

        proc, worker = _run_child(cmd, env, timeout, cancel_event)
        if proc is None:   # cancel 路径：子进程还在后台按自己的超时收尾
            _defer_cleanup(worker, tmpdir)
            tmpdir = None
            return {"ok": False, "reason": "已取消"}

        returncode = getattr(proc, "returncode", None)
        stdout = getattr(proc, "stdout", "") or ""
        stderr = getattr(proc, "stderr", "") or ""

        result, note = _load_result(result_path)
        if result is not None:
            return result     # 结果文件是唯一事实来源，原样返回（字段已补齐）

        keep_tmp = True
        _write_debug_log(tmpdir, cmd, returncode, stdout, stderr)
        reason = "生成失败：%s" % note
        detail = _last_human_line(stderr) or _last_human_line(stdout)
        if detail:
            reason += "；ADS 输出：%s" % detail
        reason += "（临时目录已保留：%s）" % tmpdir
        return {"ok": False, "reason": reason}

    except subprocess.TimeoutExpired:
        keep_tmp = True
        reason = "生成超时（>%s 秒），已终止子进程" % (
            "?" if timeout is None else ("%g" % timeout))
        if tmpdir:
            reason += "（临时目录已保留：%s）" % tmpdir
        return {"ok": False, "reason": reason}

    except DdsRunnerError as exc:
        keep_tmp = True
        reason = str(exc)
        if tmpdir:
            reason += "（临时目录已保留：%s）" % tmpdir
        return {"ok": False, "reason": reason}

    except FileNotFoundError as exc:
        keep_tmp = True
        reason = "无法启动 ADS 解释器（%s）：%s" % (
            (install or {}).get("python", "未知路径"), exc)
        if tmpdir:
            reason += "（临时目录已保留：%s）" % tmpdir
        return {"ok": False, "reason": reason}

    except subprocess.SubprocessError as exc:
        keep_tmp = True
        reason = "ADS 子进程异常退出：%s" % (type(exc).__name__,)
        detail = _last_human_line(str(exc))
        if detail:
            reason += "（%s）" % detail
        if tmpdir:
            reason += "（临时目录已保留：%s）" % tmpdir
        return {"ok": False, "reason": reason}

    except OSError as exc:
        keep_tmp = True
        reason = "启动 ADS 子进程失败：%s" % (exc.strerror or exc)
        if tmpdir:
            reason += "（临时目录已保留：%s）" % tmpdir
        return {"ok": False, "reason": reason}

    except Exception as exc:  # noqa: BLE001 - 契约：run_display 不外抛
        keep_tmp = True
        reason = "生成过程出现意外错误：%s: %s" % (type(exc).__name__, exc)
        if tmpdir:
            reason += "（临时目录已保留：%s）" % tmpdir
        return {"ok": False, "reason": reason}

    finally:
        if tmpdir and not keep_tmp:
            shutil.rmtree(tmpdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# list_variables（契约 §10，第二轮 P1）
# ---------------------------------------------------------------------------

#: 数据集变量枚举的内嵌脚本。
#:
#: 写成字符串常量而不是再新增一个 ``.py`` 文件：发布清单
#: （``release_manifest.ADDON_FILES``）不用改，脚本也从不参与本仓库的 import
#: ——它只在 ADS 自带 python.exe 里跑。脚本**顶层只依赖标准库**，
#: ``keysight.ads.dataset`` 在函数体内延迟导入（与 dds_display 同一条铁律），
#: 结果只写文件、绝不靠 stdout 传（契约 §0 铁律 2）。
_VARS_CHILD_SCRIPT = r'''# -*- coding: utf-8 -*-
"""枚举一个 ADS 数据集里的变量；结果只写 ``<result.json>``。"""

import json
import os
import sys


def _write(path, payload):
    """先写临时文件再替换：读到的结果文件绝不会是半个 JSON。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(tmp, path)


def _name_of(item):
    """``<Variable "freq">`` 取 ``.name``；没有 ``.name`` 就从 repr 里剥出来。"""
    name = getattr(item, "name", None)
    if name is None:
        text = str(item)
        prefix, suffix = '<Variable "', '">'
        if text.startswith(prefix) and text.endswith(suffix):
            text = text[len(prefix):-len(suffix)]
        name = text
    return str(name).strip()


def _names(items):
    names = []
    for item in list(items or []):
        name = _name_of(item)
        if name and name not in names:
            names.append(name)
    return names


def _blocks(dataset):
    """数据集 → 变量块列表（真实 API 是 ``dataset.varblocks`` 映射）。"""
    varblocks = getattr(dataset, "varblocks", None)
    if varblocks is not None:
        try:
            return list(varblocks.values())
        except AttributeError:
            return list(varblocks)
    try:
        return list(dataset.values())
    except Exception:
        return []


def main(argv):
    if len(argv) < 3:
        sys.stderr.write("用法：list_vars.py <dataset.ds> <result.json>\n")
        return 2
    dataset_path, result_path = argv[1], argv[2]
    result = {"ok": False, "variables": [], "ivars": [], "dvars": [],
              "reason": ""}
    try:
        if not os.path.isfile(dataset_path):
            result["reason"] = "数据集不存在：%s" % dataset_path
        else:
            import keysight.ads.dataset as dsmod   # 延迟导入：本文件顶层只许标准库
            dataset = dsmod.open(dataset_path)
            ivars, dvars, errors = [], [], []
            for block in _blocks(dataset):
                try:
                    ivars.extend(_names(getattr(block, "ivars", None)))
                    dvars.extend(_names(getattr(block, "dvars", None)))
                except Exception as exc:           # 单块读不出来不拖垮其余块
                    errors.append("%s: %s" % (type(exc).__name__, exc))
            if errors and not ivars and not dvars:
                result["reason"] = "读取数据集的变量块失败：%s" % errors[0]
            else:
                variables = list(ivars)
                for name in dvars:
                    if name not in variables:
                        variables.append(name)
                result.update({"ok": True, "ivars": ivars, "dvars": dvars,
                               "variables": variables})
    except ImportError as exc:
        result["reason"] = ("此 ADS 安装里没有可用的数据集接口"
                            "（keysight 导入失败：%s）" % exc)
    except Exception as exc:                       # noqa: BLE001 - 结果文件必须写
        result["reason"] = ("读取数据集变量时出错：%s: %s"
                            % (type(exc).__name__, exc))
    _write(result_path, result)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
'''


def _create_workdir(prefix: str = "ads_dds_") -> str:
    """给一次子进程调用建临时工作目录（契约 §10 的复用点）。"""
    return tempfile.mkdtemp(prefix=prefix)


def _as_var_names(value) -> list:
    """把任意形态的变量集合规整成「去重置空、保序」的字符串列表。"""
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    elif isinstance(value, (set, frozenset)):
        items = sorted(value, key=str)      # set 顺序不定，排序后才可断言
    else:
        items = []
    names = []
    for item in items:
        if item is None:
            continue
        text = item.strip() if isinstance(item, str) else str(item).strip()
        if not text or text in names:
            continue
        names.append(text)
    return names


def _vars_result(ok, reason: str = "", ivars=None, dvars=None) -> dict:
    """契约 §10 的固定返回形状；失败时变量集合一律为空（别让调用方用半截数据）。"""
    names_iv = _as_var_names(ivars) if ok else []
    names_dv = _as_var_names(dvars) if ok else []
    variables = list(names_iv)
    for name in names_dv:
        if name not in variables:
            variables.append(name)
    return {
        "ok": bool(ok),
        "variables": variables,
        "ivars": names_iv,
        "dvars": names_dv,
        "reason": "" if ok else str(reason or "").strip(),
    }


def _vars_from_payload(payload: dict) -> dict:
    """结果文件 → 契约 §10 的返回 dict（``variables`` 在这里统一成并集）。"""
    ok = bool(payload.get("ok"))
    reason = payload.get("reason")
    reason = reason.strip() if isinstance(reason, str) else ""
    # _load_result 会给空 reason 补一句"生成失败…"（渲染器语境），这里换成数据集的。
    if not ok and reason in ("", _DEFAULT_FAIL_REASON):
        reason = "读取数据集变量失败（子进程未给出具体原因）"
    return _vars_result(ok, reason, payload.get("ivars"), payload.get("dvars"))


def list_variables(dataset: str, *, timeout_s: float = 60.0) -> dict:
    """读出数据集里有哪些变量（供弹窗置灰 / 工具预检）。契约 §10。

    返回 ``{"ok": bool, "variables": [...], "ivars": [...], "dvars": [...],
    "reason": str}``；``variables`` 是 ``ivars + dvars`` 的去重并集（保序）。
    数据集里的名字是**方括号**形态（``S[1,1]``），转成 DDS 表达式（``S(1,1)``）
    由 :func:`dds_display.dataset_var_to_expression` 负责，本函数不转换。

    走的是 ``run_display`` 同一条通道（ADS 自带 python.exe 子进程 + 结果写文件），
    **绝不抛异常**：数据集不存在 / 打不开 / keysight 缺失 / 超时 一律
    ``ok=False`` + 中文 ``reason``。
    """
    timeout = _normalize_timeout(timeout_s)
    timeout_text = "?" if timeout is None else ("%g" % timeout)
    tmpdir = None
    keep_tmp = False
    install = None
    cmd = []
    try:
        raw = "" if dataset is None else str(dataset)
        raw = raw.strip().strip('"').strip("'").strip()
        if not raw:
            return _vars_result(False, "需要数据集路径（.ds 文件）才能读取变量")
        path = os.path.abspath(os.path.expandvars(os.path.expanduser(raw)))
        if not os.path.isfile(path):
            return _vars_result(False, "数据集不存在：%s" % path)

        # 先探测安装再建临时目录：找不到 ADS 时绝不留下垃圾目录。
        try:
            install = find_ads_install()
        except Exception:  # noqa: BLE001 - find_ads_install 理论上不抛，双保险
            install = None
        if not install:
            return _vars_result(
                False,
                "未找到 ADS 安装（HPEESOF_DIR / 注册表 / 常见路径均未命中），"
                "无法读取数据集变量")

        tmpdir = _create_workdir("ads_dds_vars_")
        script_path = os.path.join(tmpdir, "list_vars.py")
        result_path = os.path.join(tmpdir, "variables.json")
        with open(script_path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(_VARS_CHILD_SCRIPT)

        env = _build_env(install)
        cmd = [install["python"], script_path, path, result_path]

        proc, worker = _run_child(cmd, env, timeout, None)
        if proc is None:   # 没有 cancel_event 时走不到这里，仍按取消处理
            _defer_cleanup(worker, tmpdir)
            tmpdir = None
            return _vars_result(False, "读取数据集变量已取消")

        stdout = getattr(proc, "stdout", "") or ""
        stderr = getattr(proc, "stderr", "") or ""
        if os.path.isfile(result_path):
            payload, note = _load_result(result_path)
            note = note.replace("result.json", "variables.json")
        else:
            payload, note = None, "子进程没有产出 variables.json"

        if payload is not None:
            return _vars_from_payload(payload)

        keep_tmp = True
        _write_debug_log(tmpdir, cmd, getattr(proc, "returncode", None),
                         stdout, stderr)
        reason = "读取数据集变量失败：%s" % note
        detail = _last_human_line(stderr) or _last_human_line(stdout)
        if detail:
            reason += "；ADS 输出：%s" % detail
        reason += "（临时目录已保留：%s）" % tmpdir
        return _vars_result(False, reason)

    except subprocess.TimeoutExpired:
        keep_tmp = True
        reason = "读取数据集变量超时（>%s 秒），已终止子进程" % timeout_text
        if tmpdir:
            reason += "（临时目录已保留：%s）" % tmpdir
        return _vars_result(False, reason)

    except DdsRunnerError as exc:
        keep_tmp = True
        reason = str(exc)
        if tmpdir:
            reason += "（临时目录已保留：%s）" % tmpdir
        return _vars_result(False, reason)

    except FileNotFoundError as exc:
        keep_tmp = True
        reason = "无法启动 ADS 解释器（%s）：%s" % (
            (install or {}).get("python", "未知路径"), exc)
        if tmpdir:
            reason += "（临时目录已保留：%s）" % tmpdir
        return _vars_result(False, reason)

    except subprocess.SubprocessError as exc:
        keep_tmp = True
        reason = "ADS 子进程异常退出：%s" % (type(exc).__name__,)
        detail = _last_human_line(str(exc))
        if detail:
            reason += "（%s）" % detail
        if tmpdir:
            reason += "（临时目录已保留：%s）" % tmpdir
        return _vars_result(False, reason)

    except OSError as exc:
        keep_tmp = True
        reason = "启动 ADS 子进程失败：%s" % (exc.strerror or exc)
        if tmpdir:
            reason += "（临时目录已保留：%s）" % tmpdir
        return _vars_result(False, reason)

    except Exception as exc:  # noqa: BLE001 - 契约：list_variables 不外抛
        keep_tmp = True
        reason = "读取数据集变量时出现意外错误：%s: %s" % (
            type(exc).__name__, exc)
        if tmpdir:
            reason += "（临时目录已保留：%s）" % tmpdir
        return _vars_result(False, reason)

    finally:
        if tmpdir and not keep_tmp:
            shutil.rmtree(tmpdir, ignore_errors=True)
