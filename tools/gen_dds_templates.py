# -*- coding: utf-8 -*-
"""DDS 模板注册表生成器（`addon/ads_agent/dds_templates.json`）。

契约：`docs/数据展示窗口生成_接口契约_2026-11-05.md` §5。
设计背景：`docs/数据展示窗口生成_设计_2026-11-05.md` §2.4 / §4。

用法（必须在 ADS 自带的 python.exe 下运行，并给足 HPEESOF_DIR / PYTHONPATH）::

    set HPEESOF_DIR=E:\\ADS\\Programfile\\ADS2027
    set PYTHONPATH=%HPEESOF_DIR%\\tools\\python\\packages
    "%HPEESOF_DIR%\\tools\\python\\python.exe" tools/gen_dds_templates.py ^
        --dataset D:\\...\\CG_from_S.ds ^
        --out addon\\ads_agent\\dds_templates.json

对模板目录（默认 `%HPEESOF_DIR%\\circuit\\templates`，可用 `--template-dir` 覆盖）里
每个 `.ddt` 逐个：`new_dds_file(dataset)` → `insert_template(tpl)` → 遍历 `page.objects`
记录每个 plot 的归一化 kind 与 trace 表达式 → 逐条 trace 取 `.variable` 判有效。

容错约定：
- 单个模板的任何异常都只记进该模板条目（`insert_ok: false` + `error`），不中断整轮。
- 插入时 stdout 的 "The DDS file failed to load correctly:" / "Unable to find ..." 是噪音，
  只有抛异常才是真失败（实测 79 个模板里 4 个 PE_Performance_Testbench_* 必失败）。
- 每个模板都新建一个 DDS 文件（insert_template 是追加，不能在同一文件上连续插），
  用完 `close(True)` 丢弃未保存修改；close 失败也不影响结果。
- **数据集目录守卫**：`new_dds_file(dataset, work_dir)` 会把默认 dataset 目录解析为
  `<work_dir>/data`；该目录一旦缺失，DDS 不会报插入失败，但所有含变量表达式都会
  "The expression is invalid and does not have a variable."（实测过：目录重建后立即恢复）。
  因此每次建文件前都 `makedirs(<work_dir>/data)`，并校验 `default_dataset` 与目录存在。
- **重试**：某模板出现不可解析 trace 时，用全新 DDS 文件重试一次，有效结果取并集。
  这能吸收"数据集未加载"这类瞬时状态（否则同一模板两次跑出的 valid 数会漂移）。
- 输出前按模板文件名排序，保证产物稳定可 diff。

`--dataset` 可给多次：模板结构取第一个成功插入的数据集；某条 trace 只要在**任一**给定
数据集上 `.variable` 可取到即计为 valid（联合语义，对应设计稿"在多个代表性数据集上验证"）。
任一数据集插入失败即视为该模板 `insert_ok: false`。
"""

from __future__ import annotations

import argparse
import datetime as _datetime
import json
import os
import shutil
import sys
import tempfile

# DDS 类名 → 契约 §5.2 的归一化 kind；认不出的类名原样保留小写形态。
KIND_MAP = {
    "RectPlot": "rect",
    "SmithChart": "smith",
    "PolarPlot": "polar",
    "StackedPlot": "stacked",
    "Listing": "list",
}

# 模板目录相对 ADS 安装根的位置（契约 §5.1）。
TEMPLATE_SUBDIR = ("circuit", "templates")

# 错误信息 / notes 的截断长度，避免 JSON 被 DDS 的超长异常刷爆。
ERROR_CLIP = 400
NOTES_CLIP = 240

_DDS_CACHE = {}


def _log(message):
    print(message, flush=True)


def _load_dds():
    """延迟导入 keysight.ads.dds；失败时给出可操作的错误提示。"""
    if "dds" in _DDS_CACHE:
        return _DDS_CACHE["dds"], _DDS_CACHE["ObjectType"]
    try:
        import keysight.ads.dds as dds  # type: ignore[import-not-found]
        from keysight.ads.dds import ObjectType  # type: ignore[import-not-found]
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(
            "ERROR: 无法导入 keysight.ads.dds（%s: %s）。\n"
            "       请在 ADS 自带的 python.exe 下运行，并设置 HPEESOF_DIR 与 "
            "PYTHONPATH=<ADS>/tools/python/packages。\n" % (type(exc).__name__, exc)
        )
        raise SystemExit(2)
    _DDS_CACHE["dds"] = dds
    _DDS_CACHE["ObjectType"] = ObjectType
    return dds, ObjectType


def _clip(text, limit):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def resolve_template_dir(explicit=None):
    """按 --template-dir > ADS_DDS_TEMPLATE_DIR > HPEESOF_DIR 的顺序解析模板目录。"""
    if explicit:
        return os.path.abspath(explicit)
    env = os.environ.get("ADS_DDS_TEMPLATE_DIR")
    if env:
        return os.path.abspath(env)
    root = os.environ.get("HPEESOF_DIR")
    if not root:
        raise SystemExit(
            "ERROR: 未指定 --template-dir，且未设置 HPEESOF_DIR / ADS_DDS_TEMPLATE_DIR，"
            "无法定位 DDS 模板目录。"
        )
    return os.path.abspath(os.path.join(root, *TEMPLATE_SUBDIR))


def list_templates(template_dir, only=None):
    """列出模板目录下全部 .ddt（按文件名排序）。only 为可选的名称过滤列表。"""
    if not os.path.isdir(template_dir):
        raise SystemExit("ERROR: 模板目录不存在：%s" % template_dir)
    names = sorted(
        name
        for name in os.listdir(template_dir)
        if name.lower().endswith(".ddt") and os.path.isfile(os.path.join(template_dir, name))
    )
    if only:
        wanted = [token.lower() for token in only]
        names = [name for name in names if any(token in name.lower() for token in wanted)]
    if not names:
        raise SystemExit("ERROR: 模板目录里没有匹配的 .ddt：%s" % template_dir)
    return names


def _kind_of(obj, object_type):
    """DDS 图形对象 → 契约 kind。先按类名映射，再用 ObjectType 兜底，最后小写类名。"""
    name = type(obj).__name__
    if name in KIND_MAP:
        return KIND_MAP[name]
    try:
        if object_type.is_rect_plot(obj):
            return "rect"
        if object_type.is_stacked_plot(obj):
            return "stacked"
        if object_type.is_smith_chart(obj):
            return "smith"
        if object_type.is_polar_plot(obj):
            return "polar"
        if object_type.is_listing(obj):
            return "list"
    except Exception:  # noqa: BLE001 —— 兜底判定失败就退回类名
        pass
    return name.lower()


def _trace_expression(trace):
    try:
        return str(trace.expression)
    except Exception as exc:  # noqa: BLE001
        return "<unreadable %s>" % type(exc).__name__


def _trace_status(trace):
    """trace.variable 可取到即视为该 trace 在真实数据上成立（探针同口径）。"""
    try:
        variable = trace.variable
    except Exception as exc:  # noqa: BLE001
        return False, _clip("%s: %s" % (type(exc).__name__, exc), ERROR_CLIP)
    if variable is None:
        return False, "variable=None"
    return True, ""


def _snapshot(page, object_type):
    """把一个已插好模板的 page 拍成结构快照。

    返回 (plots, decorations)：
      plots = [{"kind": ..., "traces": [表达式...], "_trace_objs": [Trace...]}]
      decorations = 非 plot 顶层对象个数（Box/Text/LimitLine 等装饰物）。
    """
    plots = []
    decorations = 0
    for obj in list(page.objects):
        try:
            is_plot = object_type.is_plot(obj)
        except Exception:  # noqa: BLE001
            is_plot = hasattr(obj, "traces")
        if not is_plot:
            decorations += 1
            continue
        try:
            trace_objs = list(getattr(obj, "traces", []) or [])
        except Exception:  # noqa: BLE001
            trace_objs = []
        plots.append(
            {
                "kind": _kind_of(obj, object_type),
                "traces": [_trace_expression(trace) for trace in trace_objs],
                "_trace_objs": trace_objs,
            }
        )
    return plots, decorations


def _safe_close(dds_file):
    """丢弃未保存修改并关闭；close 自身失败不抛出。

    契约 §3.2 第 11 条：有未保存修改时裸 close() 会抛
    `RuntimeError: Unable to close the modified object.`，正确做法是 close(True)。
    """
    try:
        dds_file.close(True)  # force=True：丢弃未保存修改
        return
    except Exception:  # noqa: BLE001
        pass
    try:
        dds_file.close()
    except Exception:  # noqa: BLE001
        pass


def _dataset_key(path):
    """数据集标识：去掉目录与 .ds 后缀、转小写，用于比较 default_dataset 是否已加载。"""
    return os.path.splitext(os.path.basename(str(path)))[0].lower()


def _ensure_data_dir(work_dir):
    """new_dds_file 需要 <work_dir>/data 存在，否则数据集加载静默失败。"""
    os.makedirs(os.path.join(work_dir, "data"), exist_ok=True)


def _probe_once(dds, object_type, template_path, dataset, work_dir):
    """一次插入尝试；数据集没加载上时立刻抛错（而不是产出一堆假 invalid）。"""
    _ensure_data_dir(work_dir)
    dds_file = None
    try:
        dds_file = dds.new_dds_file(dataset, work_dir)
        # 防御：DDS 在默认 dataset 解析失败时不报插入错，只会让之后所有含变量的
        # 表达式变 invalid（"The expression is invalid and does not have a variable."），
        # 因此建完文件先硬校验数据集与它的落地目录。
        try:
            loaded = dds_file.default_dataset
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                "无法读取 default_dataset：%s: %s" % (type(exc).__name__, exc)
            )
        if _dataset_key(loaded) != _dataset_key(dataset):
            raise RuntimeError(
                "默认数据集未加载：期望 %s，实际 %s"
                % (os.path.basename(dataset), os.path.basename(str(loaded)))
            )
        data_dir = os.path.join(work_dir, "data")
        if not os.path.isdir(data_dir):
            raise RuntimeError("默认数据集目录缺失：%s" % data_dir)

        page = dds_file.pages[0]
        dds_file.insert_template(template_path)
        plots, decorations = _snapshot(page, object_type)
        slot_status = {}
        for plot_index, plot in enumerate(plots):
            for trace_index, trace in enumerate(plot["_trace_objs"]):
                slot_status[(plot_index, trace_index)] = _trace_status(trace)
        return plots, decorations, slot_status
    finally:
        if dds_file is not None:
            _safe_close(dds_file)


def _probe_dataset(dds, object_type, template_path, dataset, work_dir, attempts=2):
    """在一个数据集上插入模板，返回 (plots, decorations, slot_status)。

    slot_status: {(plot_index, trace_index): (ok, reason)}；attempts>1 时，出现不可解析
    trace 会用全新 DDS 文件重试，有效结果取并集，以吸收"数据集未加载"这类瞬时状态。
    插入本身失败的模板（实测 4 个 PE_Performance_Testbench_*）是确定性的，不重试。
    """
    attempts = max(1, int(attempts))
    structure = None
    merged = {}
    last_error = None
    for attempt in range(1, attempts + 1):
        try:
            plots, decorations, slot_status = _probe_once(
                dds, object_type, template_path, dataset, work_dir
            )
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            text = ("%s: %s" % (type(exc).__name__, exc)).lower()
            retryable = "failed to load correctly" not in text
            if attempt < attempts and retryable:
                _log(
                    "      retry[%d/%d] %s（%s）"
                    % (attempt, attempts - 1, os.path.basename(template_path), text[:120])
                )
                continue
            break
        if structure is None:
            structure = (plots, decorations)
        for slot, status in slot_status.items():
            previous = merged.get(slot)
            if previous is None or (status[0] and not previous[0]):
                merged[slot] = status
        bad = sum(1 for status in slot_status.values() if not status[0])
        if not bad:
            break
        if attempt < attempts:
            _log(
                "      retry[%d/%d] %s（%d 条不可解析，可能数据集未加载）"
                % (attempt, attempts - 1, os.path.basename(template_path), bad)
            )

    if structure is None:
        if last_error is not None:
            raise last_error
        raise RuntimeError("插入模板失败：%s" % os.path.basename(template_path))
    plots, decorations = structure
    for plot_index, plot in enumerate(plots):
        for trace_index in range(len(plot["traces"])):
            merged.setdefault((plot_index, trace_index), (False, "no status"))
    return plots, decorations, merged


def _empty_entry():
    return {
        "insert_ok": False,
        "plots": [],
        "decorations": 0,
        "traces": 0,
        "valid": 0,
        "invalid": 0,
        "notes": "",
        "error": "",
    }


def build_entry(dds, object_type, template_path, datasets, work_dir, attempts=2):
    """构造单个模板的注册表条目；任何异常都收敛成 insert_ok:false。"""
    entry = _empty_entry()
    structures = []
    slot_maps = []
    insert_errors = []
    for dataset in datasets:
        try:
            plots, decorations, slot_status = _probe_dataset(
                dds, object_type, template_path, dataset, work_dir, attempts
            )
        except Exception as exc:  # noqa: BLE001 —— 单模板失败不影响整轮
            insert_errors.append(_clip("%s: %s" % (type(exc).__name__, exc), ERROR_CLIP))
            continue
        structures.append((plots, decorations))
        slot_maps.append(slot_status)

    if insert_errors or not structures:
        # 任一给定数据集插不进去，就按契约记 insert_ok:false（结构不可信）。
        entry["error"] = insert_errors[0] if insert_errors else "未能在任何数据集上插入模板"
        return entry

    plots, decorations = structures[0]
    entry["insert_ok"] = True
    entry["plots"] = [{"kind": plot["kind"], "traces": list(plot["traces"])} for plot in plots]
    entry["decorations"] = decorations

    invalid_details = []
    total = 0
    valid = 0
    for plot_index, plot in enumerate(plots):
        for trace_index, expression in enumerate(plot["traces"]):
            total += 1
            statuses = [
                slot_map.get((plot_index, trace_index)) for slot_map in slot_maps
            ]
            statuses = [status for status in statuses if status is not None]
            if statuses and any(status[0] for status in statuses):
                valid += 1
                continue
            reason = ""
            for status in statuses:
                if status[1]:
                    reason = status[1]
                    break
            invalid_details.append(
                "%s(%s)" % (expression, reason) if reason else expression
            )

    invalid = total - valid
    entry["traces"] = total
    entry["valid"] = valid
    entry["invalid"] = invalid

    if invalid:
        detail = ", ".join(invalid_details[:3])
        if len(invalid_details) > 3:
            detail += ", ..."
        entry["notes"] = _clip(
            "%d/%d 条曲线在给定数据集上不可解析：%s" % (invalid, total, detail), NOTES_CLIP
        )
    elif total == 0:
        entry["notes"] = "无曲线（纯装饰版式，可作空白骨架）"
    return entry


def generate(datasets, out_path, template_dir=None, only=None, work_dir=None, attempts=2):
    """跑完整轮并把注册表写到 out_path；返回产物 dict。"""
    dds, object_type = _load_dds()

    template_dir = template_dir or resolve_template_dir()
    datasets = [os.path.abspath(path) for path in datasets]
    missing = [path for path in datasets if not os.path.isfile(path)]
    if missing:
        raise SystemExit("ERROR: 数据集不存在：%s" % ", ".join(missing))

    names = list_templates(template_dir, only)
    _log("模板目录：%s" % template_dir)
    _log("数据集（%d 个）：%s" % (len(datasets), ", ".join(datasets)))
    _log("待处理模板：%d 个" % len(names))

    own_work_dir = False
    if not work_dir:
        work_dir = tempfile.mkdtemp(prefix="ads_dds_templates_")
        own_work_dir = True
    # new_dds_file 会把默认 dataset 目录解析为 <path>/data；缺了会刷
    # "ERROR: Failed to change default dataset directory." 噪音，且表达式全部失效。
    _ensure_data_dir(work_dir)

    templates = {}
    try:
        for index, name in enumerate(names, 1):
            template_path = os.path.join(template_dir, name)
            try:
                entry = build_entry(
                    dds, object_type, template_path, datasets, work_dir, attempts
                )
            except Exception as exc:  # noqa: BLE001 —— 双保险，整轮不中断
                entry = _empty_entry()
                entry["error"] = _clip("%s: %s" % (type(exc).__name__, exc), ERROR_CLIP)
            templates[name] = entry
            _log(
                "[%d/%d] %-42s insert_ok=%-5s plots=%-2d traces=%-2d valid=%-2d invalid=%-2d%s"
                % (
                    index,
                    len(names),
                    name,
                    str(entry["insert_ok"]),
                    len(entry["plots"]),
                    entry["traces"],
                    entry["valid"],
                    entry["invalid"],
                    (" error=" + entry["error"][:60]) if entry["error"] else "",
                )
            )
    finally:
        if own_work_dir:
            shutil.rmtree(work_dir, ignore_errors=True)

    try:
        ads_build = str(dds.version())
    except Exception as exc:  # noqa: BLE001
        ads_build = "unknown (%s)" % type(exc).__name__

    payload = {
        "generated_at": _datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "ads_build": ads_build,
        "python": "%d.%d" % (sys.version_info[0], sys.version_info[1]),
        "datasets": datasets,
        "template_dir": template_dir,
        "templates": {key: templates[key] for key in sorted(templates)},
    }

    out_dir = os.path.dirname(os.path.abspath(out_path))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    return payload


def _print_summary(payload, out_path):
    templates = payload["templates"]
    ok = [name for name, entry in templates.items() if entry["insert_ok"]]
    failed = [name for name, entry in templates.items() if not entry["insert_ok"]]
    full = [
        name
        for name, entry in templates.items()
        if entry["insert_ok"] and entry["traces"] and entry["invalid"] == 0
    ]
    empty = [
        name
        for name, entry in templates.items()
        if entry["insert_ok"] and not entry["traces"]
    ]
    _log("")
    _log("=== 汇总 ===")
    _log(
        "模板 %d 个：insert_ok %d / 失败 %d；全通 %d；无 trace %d"
        % (len(templates), len(ok), len(failed), len(full), len(empty))
    )
    _log("全通模板：%s" % ", ".join(full))
    if empty:
        _log("无 trace：%s" % ", ".join(empty))
    if failed:
        for name in failed:
            _log("插入失败：%s（%s）" % (name, templates[name]["error"][:160]))
    _log("产物：%s（%.1f KB）" % (out_path, os.path.getsize(out_path) / 1024.0))


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="生成 DDS 模板注册表 addon/ads_agent/dds_templates.json（契约 §5）"
    )
    parser.add_argument(
        "--dataset",
        action="append",
        required=True,
        metavar="PATH",
        help="默认数据集 .ds 路径，可给多次（trace 有效性取并集）",
    )
    parser.add_argument("--out", required=True, metavar="PATH", help="产物 JSON 路径")
    parser.add_argument(
        "--template-dir",
        default=None,
        metavar="DIR",
        help="模板目录，缺省按 ADS_DDS_TEMPLATE_DIR 或 HPEESOF_DIR/circuit/templates",
    )
    parser.add_argument(
        "--template",
        action="append",
        default=None,
        metavar="SUBSTR",
        help="只处理文件名包含该子串的模板，可给多次（调试用，正式产物不要用）",
    )
    parser.add_argument(
        "--work-dir",
        default=None,
        metavar="DIR",
        help="DDS 临时文件目录，缺省用系统临时目录（只影响过程文件，不进产物）",
    )
    parser.add_argument(
        "--attempts",
        type=int,
        default=2,
        metavar="N",
        help="每个模板最多尝试次数（缺省 2；出现不可解析 trace 时才重试）",
    )
    args = parser.parse_args(argv)

    payload = generate(
        datasets=args.dataset,
        out_path=args.out,
        template_dir=args.template_dir,
        only=args.template,
        work_dir=args.work_dir,
        attempts=args.attempts,
    )
    _print_summary(payload, args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
