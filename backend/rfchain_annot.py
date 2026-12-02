"""RF 链路图 → ADS 原理图第二象限注释（2026-11-05）。

把一条 RF 信号链（放大器/滤波器/衰减器…，每级给增益与噪声系数）画成
ads_annotations:NOTE 注释件，落在**第二象限**（x<0, y>0，即四象限模板的
上左区，R-36 口径），同时按 Friis 公式算出级联累计增益/噪声系数并写进
每级标注。主电路仍在下区（y≤0），电气拓扑不受影响 —— 注释件无引脚、
不进网表。

Friis 级联噪声（线性域）：
    F_total = F1 + (F2-1)/G1 + (F3-1)/(G1*G2) + ...
dB↔线性换算用 10log10 / 10**(dB/10)。这是公开数学，非衍生自任何 AGPL 代码。

执行方式：本工具是后端本地工具，内部直接驱动 build_schematic（追加模式、
layout=explicit），因此复用既有的一整套门禁（备份、复核、几何规则），
ADS 端插件零改动。
"""

from __future__ import annotations

import math
import re

import adslog

log = adslog.get("backend.rfchain_annot")

#: 每级间距（坐标单位）。ADS 符号宽约 1，NOTE 多行文字宽约 4~6，取 8 留余量。
BLOCK_SPACING = 8.0
#: 链条基线 y。四象限模板里 VAR/控制器自动落在 y≈8 附近，取 14 避开。
CHAIN_BASE_Y = 14.0
#: 标题行相对链线的抬高。
HEADER_DY = 3.0
#: 单行文字长度上限（超出截断，防止 NOTE 互相压字）。
_LINE_CAP = 26

_NAME_RE = re.compile("^[A-Za-z0-9_\\-\\u4e00-\\u9fff ]{1,24}$")
#: 标题行单独放宽（一行承载全部汇总指标）。
_HEADER_CAP = 48


class ChainError(ValueError):
    pass


def _db(x: float) -> float:
    return 10.0 * math.log10(x)


def _lin(db_val: float) -> float:
    return 10.0 ** (db_val / 10.0)


def friis_cascade(blocks: list[dict]) -> list[dict]:
    """按信号顺序逐级累计：返回每级 {name, gain_db, nf_db, cum_gain_db,
    cum_nf_db}。第 n 级的累计值 = 前面所有级 + 本级（Friis 逐级递推，
    与 drawio 生成器同式）。"""
    out: list[dict] = []
    cum_g_lin = 1.0
    cum_f = 0.0
    seen = False
    for b in blocks:
        g_db = float(b["gain_db"])
        n_db = float(b["nf_db"])
        g_lin = _lin(g_db)
        f_lin = _lin(n_db)
        if not seen:
            cum_f = f_lin
            seen = True
        else:
            # (F_n - 1) / (G_1 * ... * G_{n-1})
            cum_f += (f_lin - 1.0) / cum_g_lin
        cum_g_lin *= g_lin
        out.append({
            "name": str(b.get("name") or f"B{len(out) + 1}"),
            "gain_db": g_db,
            "nf_db": n_db,
            "cum_gain_db": round(_db(cum_g_lin), 2),
            "cum_nf_db": round(_db(cum_f), 2),
        })
    return out


def _clip_line(s: str, cap: int = _LINE_CAP) -> str:
    s = s.strip()
    return s if len(s) <= cap else s[: cap - 1] + "…"


def plan_chain(blocks: list[dict]) -> dict:
    """算 Friis 级联并生成第二象限的 NOTE 实例清单。

    布局：信号从左往右流向原点 —— 第 i 级在 x=(i-n)*8（最后一级在
    x=-8，离原点留一格），y=CHAIN_BASE_Y；标题在链线上方。
    """
    if not (1 <= len(blocks) <= 12):
        raise ChainError(f"blocks 需要 1~12 级，收到 {len(blocks)}")
    cascade = friis_cascade(blocks)
    n = len(cascade)
    xs = [(i - n) * BLOCK_SPACING for i in range(n)]

    total_g = round(sum(b["gain_db"] for b in cascade), 2)
    total_nf = cascade[-1]["cum_nf_db"]

    instances: list[dict] = []
    title = f"RF链路级联 Friis：G共{total_g}dB，NF共{total_nf}dB"
    instances.append({
        "master": "ads_annotations:NOTE", "name": "NOTE_CHAIN_HDR",
        "x": xs[0], "y": CHAIN_BASE_Y + HEADER_DY,
        "params": {"text": _clip_line(title, _HEADER_CAP)},
    })
    for i, c in enumerate(cascade):
        text = "\n".join([
            _clip_line(f"{i + 1}. {c['name']}"),
            _clip_line(f"G {c['gain_db']:g} dB  NF {c['nf_db']:g} dB"),
            _clip_line(f"cum {c['cum_gain_db']:.1f}/{c['cum_nf_db']:.2f} dB"),
        ])
        instances.append({
            "master": "ads_annotations:NOTE",
            "name": f"NOTE_CHAIN{i + 1}",
            "x": xs[i], "y": CHAIN_BASE_Y,
            "params": {"text": text},
        })
    return {"cascade": cascade, "instances": instances,
            "total_gain_db": total_g, "total_nf_db": total_nf}


def _validate_blocks(blocks) -> list[dict]:
    if not isinstance(blocks, list):
        raise ChainError("blocks 必须是数组，每级 "
                         '{"name": "LNA", "gain_db": 15, "nf_db": 0.8}')
    out = []
    for i, b in enumerate(blocks):
        if not isinstance(b, dict):
            raise ChainError(f"blocks[{i}] 不是对象")
        name = str(b.get("name") or f"级{i + 1}")
        if not _NAME_RE.match(name):
            raise ChainError(f"blocks[{i}].name 不合法（≤24 字符，字母/数字/"
                             f"中文/空格/短横线）：{name!r}")
        try:
            g = float(b["gain_db"])
            nf = float(b["nf_db"])
        except (KeyError, TypeError, ValueError, OverflowError) as e:
            raise ChainError(f"blocks[{i}]（{name}）缺 gain_db / nf_db "
                             f"数值") from e
        if not (-60.0 <= g <= 80.0):
            raise ChainError(f"blocks[{i}]（{name}）gain_db={g} 超出 ±合理域")
        if not (0.0 <= nf <= 30.0):
            raise ChainError(f"blocks[{i}]（{name}）nf_db={nf} 超出合理域")
        out.append({"name": name, "gain_db": g, "nf_db": nf})
    return out


def annotate_rf_chain(cfg: dict, args: dict) -> dict:
    """本地工具入口：规划 → 直接驱动 build_schematic 追加写入。"""
    import tools as tools_mod  # 延迟导入避免环

    try:
        blocks = _validate_blocks(args.get("blocks"))
        plan = plan_chain(blocks)
    except ChainError as exc:
        return {"error": str(exc)}

    payload = {
        "library": str(args.get("library") or "").strip(),
        "cell": str(args.get("cell") or "").strip(),
        "layout": "explicit",
        "instances": plan["instances"],
        "connections": [],
    }
    if not payload["library"] or not payload["cell"]:
        return {"error": "需要 library 和 cell 参数，以定位目标原理图"}
    log.info("annotate_rf_chain → %s/%s（%d 级）", payload["library"] or "<缺省>",
             payload["cell"], len(blocks))
    try:
        result = tools_mod.call(cfg, "build_schematic", payload)
    except Exception as e:  # noqa: BLE001 — ADS 侧错误原样带回给模型
        return {"error": f"build_schematic 写入失败: {e}",
                "hint": "追加失败常见于目标 cell 正被 auto 布局门禁锁定；"
                        "确认 cell 已存在且非空时走追加模式即可"}
    if not isinstance(result, dict):
        return {"error": "build_schematic 未返回有效的写入结果"}
    if result.get("error") or result.get("ok") is False:
        return {**result, "error": result.get("error") or "build_schematic 未完成写入或复核"}
    placed = [i["name"] for i in plan["instances"]]
    return {
        "ok": True,
        "cell": payload["cell"],
        "quadrant": "第二象限 x<0,y>0（R-36 上左区，注释件不进网表）",
        "cascade": plan["cascade"],
        "total_gain_db": plan["total_gain_db"],
        "total_nf_db": plan["total_nf_db"],
        "placed_notes": placed,
        "build_schematic_result": result,
    }
