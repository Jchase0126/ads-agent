"""四象限布局模板测试（不需要 ADS）。

背景：2026-11-05 四象限模板落地 —— ADS 坐标系 y 向上，原点 (0,0) 为分界：

* 上左区（x<0, y>0）：库引用（INCLUDE）、VAR、MSUB、仿真控制器
  （S_PARAM/SWEEP_PLAN/OPTIM/GOAL 等），逐行排列防互压；
* 上右区（x>0, y>0）：文字/公式注释件（NOTE/TEXT/EQN/MEAS_EQN）；
* 下区（y<=0）：主电路信号链路（Term + RF 元件链），x 从 0 起横跨。

只验证 auto 布局的坐标划分，不验证网表内容 —— 网表逐字节不变是硬约束，
本文件不触碰参数/连接写入路径。

运行::

    python tests/test_quadrant_layout.py
"""

import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(HERE)
for p in (HERE, os.path.join(ROOT, "backend"), os.path.join(ROOT, "addon", "ads_agent")):
    if p not in sys.path:
        sys.path.insert(0, p)

from _harness import eq, ok, run  # noqa: E402

import ads_ops  # noqa: E402


def _quadrant_spec():
    """一条 Term+MLIN 主链 + 上左区四类注释件 + 上右区文字件。"""
    instances = [
        {"master": "ads_simulation:Term", "name": "P1"},
        {"master": "ads_tlines:MLIN", "name": "ML1",
         "params": {"Subst": "MSub1", "W": "W50", "L": "L50"}},
        {"master": "ads_tlines:MLIN", "name": "ML2",
         "params": {"Subst": "MSub1", "W": "W50", "L": "L40"}},
        {"master": "ads_simulation:Term", "name": "P2"},
        # 上左区：基板 + 两个控制器（S-PARAMETERS ×2 逐行）
        {"master": "ads_tlines:MSUB", "name": "MSub1"},
        {"master": "ads_simulation:S_Param", "name": "SP1"},
        {"master": "ads_simulation:S_Param", "name": "SP2"},
        # 上左区：模型包含件（master 名含 INCLUDE，实测识别口径）
        {"master": "Infineon_Include_RF", "name": "INC1"},
        # 上右区：文字/公式注释件
        {"master": "ads_annotations:NOTE", "name": "NOTE1",
         "params": {"text": "四分之一波长阻抗变换"}},
        {"master": "ads_simulation:Eqn", "name": "MEQ1",
         "params": {"expr": "gain=db(S(2,1))"}},
    ]
    conns = [
        {"a": ["P1", 2], "b": ["ML1", 1]},
        {"a": ["ML1", 2], "b": ["ML2", 1]},
        {"a": ["ML2", 2], "b": ["P2", 2]},
        {"a": ["P1", 1], "b": ["GND1", 1]},
        {"a": ["P2", 1], "b": ["GND2", 1]},
    ]
    var = {"name": "VAR1", "values": {
        "W50": "3.06 mm", "L50": "6.96 mm", "L40": "5.2 mm"}}
    return instances, conns, var


def _is_annot(instances, name):
    if name == "VAR1":
        return True
    spec = next(s for s in instances if s["name"] == name)
    return (ads_ops._master_short(spec["master"]) in ads_ops._AUTO_ANNOT_MASTERS
            or bool(ads_ops._AUTO_INCLUDE_RE.search(spec["master"])))


def test_var_and_controllers_above_circuit_upper_left():
    """R-37：VAR/MSUB/INCLUDE/控制器排电路上方上左区。"""
    instances, conns, var = _quadrant_spec()
    placed = ads_ops.auto_layout_positions(instances, conns, var)
    ys = {n: placed[n]["y"] for n in placed}
    for n in ("VAR1", "MSub1", "SP1", "SP2", "INC1"):
        ok(ys[n] > 0, f"{n} 应在上区 y>0: {placed[n]}")
        ok(placed[n]["x"] < 0, f"{n} 应在上左区 x<0: {placed[n]}")
    # 电路区在下方
    for n in ("P1", "ML1", "ML2", "P2"):
        ok(ys[n] <= 0, f"电路件 {n} 应在下区 y<=0: {placed[n]}")


def test_notes_on_upper_right():
    """R-38：NOTE/TEXT/EQN/MEAS_EQN 排上右区。"""
    instances, conns, var = _quadrant_spec()
    placed = ads_ops.auto_layout_positions(instances, conns, var)
    circuit_max_x = max(placed[n]["x"] for n in ("P1", "ML1", "ML2", "P2"))
    for n in ("NOTE1", "MEQ1"):
        ok(placed[n]["x"] > circuit_max_x,
           f"{n} 应排电路最右元件右侧: {placed[n]} (电路 x_max={circuit_max_x})")
        ok(placed[n]["y"] > 0, f"{n} 应在上区 y>0: {placed[n]}")


def test_circuit_below_annotation_zone():
    """R-39：主电路位于原点下方，不侵入注释区（含 ≥1.0 间隔）。"""
    instances, conns, var = _quadrant_spec()
    placed = ads_ops.auto_layout_positions(instances, conns, var)
    annot_min_y = min(placed[n]["y"] for n in placed if _is_annot(instances, n))
    circuit_max_y = max(placed[n]["y"] for n in placed if not _is_annot(instances, n))
    ok(circuit_max_y <= 0,
       f"电路最高点应在原点下方: {circuit_max_y}")
    ok(annot_min_y - circuit_max_y >= 1.0,
       f"注释区与电路行应留 ≥1.0 间隔: annot_min_y={annot_min_y} "
       f"circuit_max_y={circuit_max_y}")


def test_circuit_x_starts_at_zero():
    """整体平移后电路区 x 从 0 起（下区横跨 x>=0）。"""
    instances, conns, var = _quadrant_spec()
    placed = ads_ops.auto_layout_positions(instances, conns, var)
    circuit_min_x = min(placed[n]["x"] for n in ("P1", "ML1", "ML2", "P2"))
    eq(circuit_min_x, 0.0, f"电路最左元件 x 应从 0 起: {circuit_min_x}")


def test_multiple_controllers_stacked_no_overlap():
    """R-37：同区多控制器逐行排列不互压（行距 2.2 递增）。"""
    instances, conns, var = _quadrant_spec()
    placed = ads_ops.auto_layout_positions(instances, conns, var)
    y1, y2 = placed["SP1"]["y"], placed["SP2"]["y"]
    ok(y2 > y1, f"第二个控制器应排更高一行: SP1={y1} SP2={y2}")
    ok(y2 - y1 >= 2.2 - 1e-9,
       f"控制器行距应 ≥ 行高 2.2: {y2 - y1}")
    # INCLUDE 也参与逐行，不与控制器同行互压
    ok(placed["INC1"]["y"] != placed["SP1"]["y"]
       or placed["INC1"]["x"] != placed["SP1"]["x"],
       f"INCLUDE 不应与控制器同位互压: {placed['INC1']} vs {placed['SP1']}")


def test_rules_registered_quadrant():
    """R-36..R-39 四条布局规则已注册且指向本测试文件。"""
    import schematic_rules as sr
    for rid in ("R-36", "R-37", "R-38", "R-39"):
        r = sr.LAYOUT_RULES[rid]
        eq(r.stages[0], sr.STAGE_LAYOUT, f"{rid} 应挂在 STAGE_LAYOUT")
        eq(r.primitive, sr.PRIM_NONE, f"{rid} 应为 PRIM_NONE")
        ok("test_quadrant_layout.py" in r.test, f"{rid}.test 应指向本文件")


if __name__ == "__main__":
    raise SystemExit(run(globals()))
