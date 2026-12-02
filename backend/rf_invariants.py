# -*- coding: utf-8 -*-
"""Executable RF Signal-Path Theory & Physical Invariants.

Pure standard library at import time; optional ``numpy`` (via ``linsolve``) is
imported lazily ONLY when frequency-domain active stability evaluation
(``active_stability=True``) is requested.

Provides two core capabilities:
1. ``ELEMENT_EFFECTS`` & ``explain_element_effects(query)``: structured RF
   theory knowledge cards explaining how fundamental series/shunt RLC, LC, LR,
   and bias-choke configurations affect DC, low-frequency, high-frequency,
   phase, and signal-path integrity.
2. ``check_invariants(ir, band, ...)``: executable signal-path guardrails that
   detect broken signal paths, destructive shunt shorts, blocking series
   impedances, DC-path breaks, mistuned bias-feed resonances, practical SMD
   self-resonance risks, and active two-port instability.
"""

from __future__ import annotations

import copy
import math
from collections import deque

import circuit_ir

__all__ = [
    "ELEMENT_EFFECTS",
    "explain_element_effects",
    "check_invariants",
    "check_invariants_handler",
    "explain_element_effects_handler",
]

GROUND = circuit_ir.GROUND
_TWO_PI = 2.0 * math.pi

_FREQ_UNIT_SCALE = {
    "": 1.0,
    "hz": 1.0,
    "hertz": 1.0,
    "khz": 1e3,
    "mhz": 1e6,
    "ghz": 1e9,
    "thz": 1e12,
}

_FEED_NODE_TOKENS = (
    "vdd", "vcc", "vss", "vee", "bias", "feed", "rfc", "choke", "dc", "supply", "vb", "vg", "vd",
)
_FEED_ROLE_TOKENS = ("choke", "bypass", "bias", "feed", "rfc", "isolation")

# ---------------------------------------------------------------------------
# 1. Structured RF Signal-Path Theory Table
# ---------------------------------------------------------------------------

ELEMENT_EFFECTS: dict[str, dict] = {
    "series_L": {
        "id": "series_L",
        "name": "串联电感（Series Inductor）",
        "placement": "series",
        "impedance_formula": "Z = jωL",
        "dc_effect": "直流短路直通（ω→0 时 |Z|→0），提供直流偏置连续通路。",
        "low_freq_effect": "低频呈低感抗（|XL| = ωL << Z0），信号近无损直通。",
        "high_freq_effect": "高频呈高感抗（|XL| = ωL >> Z0），阻断高频信号并按 −20 dB/dec 滚降。",
        "phase_effect": "lag",
        "signal_risk": (
            "串联过大电感在带内呈高阻（|XL(f_low)| = 2πf_low·L > 20·Z0），会直接阻断射频信号"
            "进入后级；此外大电感在高频段容易发生自谐振（SRF 落入带内），失去电感特性甚至变为容性。"
        ),
        "typical_use": "低通滤波器串联臂、L/T/π 阻抗匹配串联臂、串联感性去耦。",
        "placement_effects": {
            "input": (
                "串在 50Ω 源与输入端（器件栅/基极）之间时，高频段感抗线性升高会直接反射源功率、恶化源端驻波 S11 并抬高前端噪声系数；"
                "合理取值可抵消输入寄生电容完成低通匹配。其滞后相移沿输入阻抗圆图等电阻圆顺时针移动，直接参与输入匹配调谐。"
            ),
            "output": (
                "串在输出端与负载匹配网络之间时，流过已放大的大信号电流，绕组直流电阻与有限 Q 值损耗会转化为显著的绝对功率损失与发热，制约输出功率容量。"
                "其滞后相移参与输出端等电阻圆阻抗变换，常用于吸收器件输出电容并兼顾高次谐波串联抑制与输出驻波 S22 改善。"
            ),
            "interstage": (
                "串在两级之间的 50Ω 级间节点时，衰减的是经前级放大后的信号，同等 dB 插损的绝对功率代价远高于输入口，且感抗随频率上升形成负斜率增益整形。"
                "滞后相移与前级输出电容、后级输入电容共同参与级间谐振匹配，感值失配易在带内引发增益滚降或带边尖峰。"
            ),
        },
        "keywords": ["series", "inductor", "L", "串联", "电感", "低通", "高阻", "lag", "滞后"],
    },
    "shunt_L": {
        "id": "shunt_L",
        "name": "并联电感接地（Shunt Inductor to Ground）",
        "placement": "shunt",
        "impedance_formula": "Z = jωL",
        "dc_effect": "直流对地短路（ω→0 时 |Z|→0），将节点直流电位拉至地或偏置参考点。",
        "low_freq_effect": "低频呈低感抗（|XL| = ωL << Z0），把低频信号直接旁路短路到地（+20 dB/dec 高通滚降）。",
        "high_freq_effect": "高频呈高感抗（|XL| = ωL >> Z0），对高频信号近似开路、不加载通道。",
        "phase_effect": "lead",
        "signal_risk": (
            "并联小电感在工作频段低端感抗过小（2πf_low·L < 0.2·Z0），会把低频射频信号直接"
            "分流/短路到地，导致信号难以进入后级；若用于偏置馈电，须保证带内感抗远大于 Z0。"
        ),
        "typical_use": "高通滤波器并联臂、高通型阻抗匹配、ESD 直流接地通路、射频扼流（大 L）。",
        "placement_effects": {
            "input": (
                "并联在 50Ω 源与输入口对地之间时，低频小感抗会直接吃掉源功率并将其短路到地，剧烈恶化低频源驻波 S11 与系统噪声系数。"
                "超前相移沿输入导纳等电导圆向感性半平面移动，可用于抵消输入寄生电容并提供 ESD 直流接地路径。"
            ),
            "output": (
                "并联在输出口与负载之间时，需承受放大后的大信号交流电流及潜在直流电流，低频分流会拉低输出负载阻抗、恶化输出驻波 S22 并压缩饱和输出功率。"
                "超前相移参与输出端并联导纳调谐以吸收输出电容，大感值时亦可在不显著加载带内信号的前提下提供直流泄放。"
            ),
            "interstage": (
                "并联在两级之间对地时，同时对前级输出与后级输入加载，低频段会将前级已放大的信号旁路到地以压低低频过增益、塑造高通平坦度，但绝对功率消耗大于输入口。"
                "其超前相移与前后级寄生电容共同决定级间并联谐振点，直接影响级间匹配带宽与稳定性。"
            ),
        },
        "keywords": ["shunt", "inductor", "L", "并联", "电感", "接地", "高通", "分流", "短路", "lead", "超前"],
    },
    "series_C": {
        "id": "series_C",
        "name": "串联电容（Series Capacitor）",
        "placement": "series",
        "impedance_formula": "Z = 1/(jωC)",
        "dc_effect": "直流开路隔断（ω→0 时 |Z|→∞），隔离前后级直流偏置。",
        "low_freq_effect": "低频呈高容抗（|XC| = 1/(ωC) >> Z0），阻断低频信号（+20 dB/dec 高通响应）。",
        "high_freq_effect": "高频呈低容抗（|XC| = 1/(ωC) << Z0），高频信号低损直通。",
        "phase_effect": "lead",
        "signal_risk": (
            "串联极小电容在工作频段高端容抗仍然过大（1/(2πf_high·C) > 20·Z0），在带内呈高阻，"
            "会阻断射频信号进入后级；同时任何串联电容都会切断 P1→P2 的直流通路。"
        ),
        "typical_use": "级间隔直耦合电容（DC Block）、高通滤波器串联臂、高通匹配网络。",
        "placement_effects": {
            "input": (
                "串在 50Ω 源与输入口之间时，用于隔离外部源直流与器件栅/基极偏置；若容值偏小，低频高容抗会反射源功率、恶化低端源驻波 S11 并推高前端噪声系数。"
                "其超前相移沿输入阻抗等电阻圆逆时针移动，参与输入高通匹配并可抵消键合线串联寄生电感。"
            ),
            "output": (
                "串在输出口与负载之间时，既隔离输出供电直流又承载放大后的大信号电压与射频电流，电容 ESR 损耗会直接转化为可观的绝对功率损失，需核算耐压与额定电流。"
                "超前相移参与输出匹配阻抗变换，容值不足会在低频端抬高输出驻波 S22 并造成输出功率回落。"
            ),
            "interstage": (
                "串在两级之间时，是隔离前级漏/集电极高电位与后级栅/基极偏置的关键隔直件；容值偏小会在低频段阻断前级已放大信号，既损失绝对功率又引入高通增益斜率。"
                "超前相移直接参与级间串联谐振与相位对准，而盲目取过大容值则需防范封装 ESL 引发的带内寄生谐振。"
            ),
        },
        "keywords": ["series", "capacitor", "C", "串联", "电容", "隔直", "dc_block", "高通", "lead", "超前"],
    },
    "shunt_C": {
        "id": "shunt_C",
        "name": "并联电容接地（Shunt Capacitor to Ground）",
        "placement": "shunt",
        "impedance_formula": "Z = 1/(jωC)",
        "dc_effect": "直流开路（ω→0 时 |Z|→∞），不影响节点直流偏置。",
        "low_freq_effect": "低频呈高容抗（|XC| = 1/(ωC) >> Z0），对低频信号几乎无加载。",
        "high_freq_effect": "高频呈低容抗（|XC| = 1/(ωC) << Z0），将高频信号旁路短路到地（−20 dB/dec 低通滚降）。",
        "phase_effect": "lag",
        "signal_risk": (
            "并联过大电容在工作频段高端容抗过小（1/(2πf_high·C) < 0.2·Z0），会把带内高频射频"
            "信号直接旁路短路到地，使信号无法进入后级；大电容还需警惕 ESL 引起的自谐振。"
        ),
        "typical_use": "低通滤波器并联臂、低通匹配网络、电源节点射频旁路接地。",
        "placement_effects": {
            "input": (
                "并联在 50Ω 源与输入口对地之间时，高频段容抗降低会直接吃掉高频源功率并旁路到地，导致高频端源驻波 S11 恶化与前端灵敏度下降。"
                "其滞后相移沿输入导纳等电导圆向容性半平面移动，常与串联电感配合实现输入低通阻抗匹配。"
            ),
            "output": (
                "并联在输出口对地之间时，对放大后的基波高频端与高次谐波同时呈现低阻分流，合理选值可改善输出驻波 S22 并抑制二/三次谐波，但容值过大会直接压缩高端输出功率并考验耐压与无功电流容量。"
                "滞后相移参与输出低通匹配网络及谐波端接相位调节。"
            ),
            "interstage": (
                "并联在两级之间对地时，与前后级端口阻抗并联形成低通节点，高频段会大量分流前级放大后的信号、压低高端增益并改变带内增益平坦度。"
                "其滞后相移与级间串联电感或互连寄生电感共同决定级间谐振频率，需防止形成带边寄生谐振峰。"
            ),
        },
        "keywords": ["shunt", "capacitor", "C", "并联", "电容", "接地", "旁路", "低通", "lag", "滞后"],
    },
    "series_R": {
        "id": "series_R",
        "name": "串联电阻（Series Resistor）",
        "placement": "series",
        "impedance_formula": "Z = R",
        "dc_effect": "直流导通但引入恒定电阻压降与功率损耗。",
        "low_freq_effect": "与频率无关的串联电阻衰减，S21 = 2·Z0/(2·Z0 + R)。",
        "high_freq_effect": "与频率无关的串联电阻衰减（理想模型），全带消耗信号功率。",
        "phase_effect": "zero",
        "signal_risk": (
            "串联过大电阻（R > 10·Z0）会在全频段引入严重插入损耗（>15 dB）并显著恶化前端噪声系数，"
            "阻碍信号进入后级；小阻值串联电阻仅用于有源级稳定性阻尼或电阻衰减器。"
        ),
        "typical_use": "有源级栅极/基极稳定化电阻、T/π/L 型宽带衰减器串联臂。",
        "placement_effects": {
            "input": (
                "串在 50Ω 源与输入口（器件栅/基极）之间时，全频段耗散源功率且其插损几乎 1:1 计入整机噪声系数，虽能改善输入回波和低频稳定度，但对低噪放灵敏度代价极高。"
                "因其零相移特性，只向右平移输入实部阻抗而不改变输入匹配电抗斜率。"
            ),
            "output": (
                "串在输出口与负载之间时，串联承受全链路最大的放大输出电流，相同阻值引起的 I²R 绝对功率损耗、温升与 P1dB 压缩远比输入口严峻，须严格校核功率容量。"
                "零相移使其在不偏移输出谐振频率的前提下压低输出端反射峰值与增益，通常仅小阻值用于稳定或宽带衰减器。"
            ),
            "interstage": (
                "串在两级之间时，耗散的是前级已放大的信号（绝对功耗大于输入口），但因处于前级增益之后，对整机噪声系数的恶化被前级增益大幅稀释，适合用于级间稳幅与稳定化。"
                "零相移不改变级间谐振中心频率，但会压低级间谐振 Q 值、改善级间驻波与宽带增益平坦度。"
            ),
        },
        "keywords": ["series", "resistor", "R", "串联", "电阻", "插损", "衰减", "稳定", "zero"],
    },
    "shunt_R": {
        "id": "shunt_R",
        "name": "并联电阻接地（Shunt Resistor to Ground）",
        "placement": "shunt",
        "impedance_formula": "Z = R",
        "dc_effect": "直流经 R 导通接地，会消耗偏置电流或作为泄放/端接电阻。",
        "low_freq_effect": "全频段分流加载输入/输出节点，S21 = 2R/(Z0 + 2R)。",
        "high_freq_effect": "全频段分流加载信号，R 越小分流损耗越严重。",
        "phase_effect": "zero",
        "signal_risk": (
            "低阻并联接地（R < 0.2·Z0）会严重加载并分流输入/级间射频信号，大部分信号功率被"
            "分流到地消耗，导致信号难以进入后级。"
        ),
        "typical_use": "宽带低频稳定化负载、衰减器并联臂、电阻端接。",
        "placement_effects": {
            "input": (
                "并联在 50Ω 源与输入口对地之间时，全频段直接吃掉源功率并注入热噪声，阻值偏低会严重拉低输入阻抗、恶化源端驻波 S11 并推高系统噪声系数。"
                "零相移使其只增加输入电导而不偏移输入电抗，通常仅以较大阻值或串联隔直后用于稳定化端接。"
            ),
            "output": (
                "并联在输出口对地之间时，直接分流已放大的输出信号并可能分走直流偏置电流，造成显著的绝对功率损耗与散热压力，同时拉偏输出驻波 S22 并降低附加效率。"
                "零相移特性不改变输出匹配谐振点，但在高功率输出级极易成为功率容量瓶颈。"
            ),
            "interstage": (
                "并联在两级之间对地时，同时加重前级负载并降低后级源阻，分流的是前级已放大的信号，绝对功率代价高于输入口但对级联噪声系数影响小得多。"
                "零相移阻尼可有效抑制级间高 Q 寄生峰、拓宽级间匹配带宽并提升宽带增益平坦度。"
            ),
        },
        "keywords": ["shunt", "resistor", "R", "并联", "电阻", "接地", "加载", "分流", "衰减", "zero"],
    },
    "lc_series_shunt": {
        "id": "lc_series_shunt",
        "name": "串联 LC 接地陷波（Series-LC Shunt Notch）",
        "placement": "shunt",
        "impedance_formula": "Z = j(ωL − 1/(ωC)), f0 = 1/(2π√(LC))",
        "dc_effect": "直流被电容隔断（开路），不影响节点直流偏置。",
        "low_freq_effect": "远低于 f0 时支路呈高容抗，对通带信号加载很小；逼近 f0 时阻抗迅速下降。",
        "high_freq_effect": "远高于 f0 时支路呈高感抗，信号再次恢复直通；谐振点 f0 处 Z≈0 形成深陷波。",
        "phase_effect": "resonant_flip",
        "signal_risk": (
            "在串联谐振频率 f0 处对地近似短路（深度陷波）；若 f0 误落入工作通带，或特征阻抗 "
            "Zch = √(L/C) 过小导致全带 |Z| < 0.2·Z0，通带射频信号会被严重分流短路到地。"
        ),
        "typical_use": "带阻陷波器、谐波/镜像/干扰频点定向抑制、椭圆/Cauer 滤波器传输零点。",
        "placement_effects": {
            "input": (
                "并联在输入口对地之间时，可在 f0 处将带外强干扰或镜像信号短路到地、防止前级阻塞饱和，但 f0 附近源端驻波 S11 接近全反射，若 f0 落入通带会直接吃光源功率并毁坏噪声系数。"
                "跨越 f0 时相位由容性骤翻为感性，在靠近通带边沿处会显著扰动输入匹配相位轨迹。"
            ),
            "output": (
                "并联在输出口对地之间时，常用于定向短路二/三次谐波或杂散信号，谐振点处支路承受大信号循环电流并受器件 Q 值与额定电流制约，且通带残留电抗会影响输出驻波 S22。"
                "其 f0 处相位翻转特性可用于输出谐波短路定相，提升功放效率与频谱纯度。"
            ),
            "interstage": (
                "并联在两级之间对地时，可定点滤除前级产生的谐波、本振泄漏或带外过增益，但 f0 处近似短路会使前级在该频点看到极低负载，需核查前级稳定度并承担通带残留损耗带来的绝对功率代价。"
                "跨越 f0 的相位翻转会改变级间群时延，与相邻级间电抗耦合时易在陷波两侧诱发寄生谐振峰。"
            ),
        },
        "keywords": ["shunt", "lc", "notch", "trap", "resonator", "陷波", "串联谐振", "接地", "零点"],
    },
    "lc_parallel_shunt": {
        "id": "lc_parallel_shunt",
        "name": "并联 LC 接地槽路（Parallel-LC Shunt Tank）",
        "placement": "shunt",
        "impedance_formula": "Z = jωL / (1 − ω²LC), f0 = 1/(2π√(LC))",
        "dc_effect": "直流经电感对地短路（提供直流接地通路）。",
        "low_freq_effect": "低于 f0 时支路呈低感抗，将低频信号旁路到地（+20 dB/dec 上升沿）。",
        "high_freq_effect": "高于 f0 时支路呈低容抗，将高频信号旁路到地（−20 dB/dec 下降沿）；f0 处呈高阻直通。",
        "phase_effect": "resonant_flip",
        "signal_risk": (
            "仅在谐振频率 f0 附近呈现高阻抗让信号通过；一旦谐振频率失谐偏离工作频段，或者 "
            "Zch = √(L/C) 过小导致带宽过窄，带内信号会被电感或电容直接分流短路到地。"
        ),
        "typical_use": "带通滤波器并联谐振节、调谐放大器槽路负载、带外双向抑制。",
        "placement_effects": {
            "input": (
                "并联在输入口对地之间时，仅在 f0 附近呈高阻放行源信号，带外高低频均被短路到地从而实现输入带通预选，但槽路有限 Q 值带来的损耗直接计入前端噪声系数，失谐会令源驻波 S11 剧烈恶化。"
                "跨越 f0 时导纳由感性翻转为容性，其相位斜率直接参与输入带通匹配。"
            ),
            "output": (
                "并联在输出口对地之间时，作为调谐输出槽路在 f0 处呈现高阻以最大化基波功率输出，同时短路高低频带外杂散与谐波、改善输出驻波 S22；槽路内部循环无功电流随有载 Q 放大，直接考验功率容量。"
                "跨越 f0 的相位翻转决定输出匹配网络的相位对称性与带边回波恶化速度。"
            ),
            "interstage": (
                "并联在两级之间对地时，在 f0 处高阻直通、带外双向分流前级已放大的无用频谱，能显著增强级间选择性与带外稳定度，而通带有限 Q 损耗消耗的是前级放大后的绝对功率。"
                "跨越 f0 的相位翻转直接主导级间谐振中心与增益平坦度，极易受前后级寄生电容偏谐影响。"
            ),
        },
        "keywords": ["shunt", "lc", "parallel", "tank", "bandpass", "带通", "槽路", "并联谐振", "接地"],
    },
    "lc_series_series": {
        "id": "lc_series_series",
        "name": "串联 LC 串入通路（Series-LC Series Bandpass）",
        "placement": "series",
        "impedance_formula": "Z = j(ωL − 1/(ωC)), f0 = 1/(2π√(LC))",
        "dc_effect": "直流被电容隔断（开路），阻断直流通路。",
        "low_freq_effect": "低于 f0 时容抗占优呈高阻，阻断低频信号（+20 dB/dec）。",
        "high_freq_effect": "高于 f0 时感抗占优呈高阻，阻断高频信号（−20 dB/dec）；f0 处 Z≈0 低损直通。",
        "phase_effect": "resonant_flip",
        "signal_risk": (
            "仅在 f0 附近呈低阻抗；若 f0 偏离工作频段或 Zch = √(L/C) 过大，带内串联阻抗过高，"
            "会把工作信号阻断在前端无法到达后级。"
        ),
        "typical_use": "带通滤波器串联谐振臂、窄带选频耦合。",
        "placement_effects": {
            "input": (
                "串在 50Ω 源与输入口之间时，在 f0 附近低损直通并天然隔直，带外则呈高阻将干扰反射回源端；一旦谐振偏频或通带内 Q 损耗偏高，会直接恶化输入驻波 S11 并推高噪声系数。"
                "跨越 f0 时阻抗由容性翻转为感性，串联相移直接参与输入选频匹配与通带相位线性度。"
            ),
            "output": (
                "串在输出口与负载之间时，串联承载全部基波输出电流并在带外呈高阻抑制杂散；高有载 Q 下电感与电容两端会出现高于端口电压数倍的谐振高压，制约功率容量并引入绝对功率损耗与输出驻波 S22 敏感度。"
                "跨越 f0 的相位翻转主导输出端带通匹配轨迹。"
            ),
            "interstage": (
                "串在两级之间时，同时完成级间隔直与选频耦合，将前级放大后的基波高效馈入后级而阻隔带外噪声，但通带串联损耗以更大绝对功率代价消耗前级输出。"
                "跨越 f0 的相位翻转直接参与级间串联谐振与带宽控制，与前后级电抗失配时易造成级间增益掉坑或双峰不平坦。"
            ),
        },
        "keywords": ["series", "lc", "bandpass", "resonator", "串联谐振", "带通", "选频"],
    },
    "lc_parallel_series": {
        "id": "lc_parallel_series",
        "name": "并联 LC 串入通路（Parallel-LC Series Notch）",
        "placement": "series",
        "impedance_formula": "Z = jωL / (1 − ω²LC), f0 = 1/(2π√(LC))",
        "dc_effect": "直流经电感直通，保持直流连续性。",
        "low_freq_effect": "低于 f0 时感抗小、信号直通；逼近 f0 时阻抗急剧升高。",
        "high_freq_effect": "高于 f0 时容抗小、信号直通；谐振点 f0 处阻抗趋于无穷大形成串联开路陷波。",
        "phase_effect": "resonant_flip",
        "signal_risk": (
            "在谐振频率 f0 处呈极高阻（理想开路陷波）；若 f0 误落入工作通带，会直接阻断通带信号"
            "向后级传输。设计为椭圆低通/陷波时，须确保 f0 落在阻带而非通带。"
        ),
        "typical_use": "串联开路陷波器、椭圆/Cauer 低通滤波器串联零点臂、谐波/本振泄漏抑制。",
        "placement_effects": {
            "input": (
                "串在 50Ω 源与输入口之间时，在阻带 f0 处呈高阻将强干扰或镜像反射在源外且维持直流连续；若 f0 距通带过近，通带边缘的残留电抗会恶化源端驻波 S11 并增加前端噪声系数。"
                "跨越 f0 的相位翻转会在阻带边缘引发剧烈群时延起伏，输入匹配需预留足够频率间隔。"
            ),
            "output": (
                "串在输出口与负载之间时，可在阻带 f0 处串联开路阻塞高次谐波或本振泄漏并允许直流通过；谐振点处支路承受高谐振电压与内部循环电流，须校核耐压与功率容量，通带残留损耗亦会压缩输出功率并影响输出驻波 S22。"
                "通带临近 f0 一侧的残留相移需纳入输出匹配综合补偿。"
            ),
            "interstage": (
                "串在两级之间时，定点开路抑制前级泄漏的谐波或本振，但直流经电感直通（前后级偏置不同时需另串隔直电容），且通带串联损耗吃掉的是前级已放大的功率。"
                "跨越 f0 的相位翻转在通带边沿引入陡峭相移，与级间并联电容叠加时容易偏移级间谐振并引起带边增益纹波。"
            ),
        },
        "keywords": ["series", "lc", "parallel", "notch", "bandstop", "elliptic", "陷波", "并联谐振", "椭圆"],
    },
    "lr_shunt": {
        "id": "lr_shunt",
        "name": "LR 串联接地（Lossy Damped Shunt LR）",
        "placement": "shunt",
        "impedance_formula": "Z = R + jωL",
        "dc_effect": "直流经 R 导通到地（提供受控电阻的直流回流/偏置通路）。",
        "low_freq_effect": "低频阻抗趋近于 R，为低频潜在不稳定频段提供阻尼吸收。",
        "high_freq_effect": "高频感抗 ωL >> R，支路趋近开路，几乎不损耗工作频带内的射频信号。",
        "phase_effect": "lead",
        "signal_risk": (
            "若带内低端阻抗 |R + jωL| 过小（如 L 过小且 R 偏低，|Z(f_low)| < 0.2·Z0），会在带内"
            "严重分流并衰减射频信号，恶化增益与噪声系数。"
        ),
        "typical_use": "栅极/基极低频稳定化阻尼支路、有耗偏置馈电、抑制偏置网络寄生谐振。",
        "placement_effects": {
            "input": (
                "并联在 50Ω 源与输入口（栅/基极）对地之间时，低频由 R 吸收不稳定能量改善低频 K 因子、高频由 ωL 隔离以保护源信号；若 L 偏小使带内低端仍有明显电阻分流，会直接恶化源驻波 S11 并显著抬高噪声系数。"
                "过渡频段的超前相移参与输入导纳修正，用于折中输入匹配与稳定裕度。"
            ),
            "output": (
                "并联在输出口对地之间时，低频提供有耗阻尼以抑制输出端低频寄生振荡，工作带内靠高感抗减少对已放大信号的加载；若带内隔离不足，R 会分流大信号电流造成显著功耗发热、输出功率回退与输出驻波 S22 偏离。"
                "带内低端的超前相移叠加于输出匹配导纳，需计入输出匹配预算。"
            ),
            "interstage": (
                "并联在两级之间对地时，是经典的级间低频稳定化与增益均衡支路：在低频高增益区吸收前级放大后的多余能量压平低频增益并抑振，高频带内近似开路保住高端增益，且对系统噪声系数代价远小于输入口。"
                "其超前相移与级间寄生电容共同作用，参与级间过渡频段谐振阻尼与平坦度塑造。"
            ),
        },
        "keywords": ["shunt", "lr", "damping", "lossy", "feed", "bias", "阻尼", "馈电", "稳定"],
    },
    "bias_choke_shunt": {
        "id": "bias_choke_shunt",
        "name": "偏置扼流电感 + 旁路电容馈电（RF Choke + Bypass Shunt Feed）",
        "placement": "shunt",
        "impedance_formula": "Z = jωL_rfc + 1/(jωC_bypass), f_res = 1/(2π√(L_rfc·C_bypass))",
        "dc_effect": "直流经扼流电感 L_rfc 零压降注入射频节点，旁路电容 C_bypass 对直流开路隔离电源。",
        "low_freq_effect": "在串联谐振 f_res 处支路阻抗跌零（对交流地短路），因此 f_res 必须远低于工作频段低端 f_low。",
        "high_freq_effect": "在带内（f_low..f_high）C_bypass 呈交流短路、L_rfc 呈高感抗（|XL| >> Z0），隔离 RF 与电源；过高频率需防范 L_rfc 自谐振。",
        "phase_effect": "resonant_flip",
        "signal_risk": (
            "接在射频信号节点到电源/交流地之间的偏置扼流支路，必须同时满足：(1) 馈电串联谐振频率 "
            "f_res = 1/(2π√(LC)) < f_low（远低于带内最低频）；(2) 带内最低频处感抗 |XL(f_low)| >= 3·Z0"
            "（推荐 5–10·Z0）；(3) 扼流电感自谐振频率 SRF 高于最高工作频率 f_high。否则 RF 信号会被"
            "偏置支路分流短路或因自谐振失效，根本无法正常进入后级！"
        ),
        "typical_use": "放大器漏极/集电极/栅极偏置馈电（Bias-T）、有源电路直流供电隔离。",
        "placement_effects": {
            "input": (
                "接在输入口（栅/基极偏置节点）对地之间时，带内感抗不足会把微弱源信号经旁路电容直接分流到地，导致源驻波 S11 剧烈恶化、前端噪声系数飙升；因栅/基极直流电流小，可选用高感值高 SRF 细线电感。"
                "其串联谐振 f_res 的相位翻转必须远低于工作带下限，避免输入匹配相位在带边出现折返。"
            ),
            "output": (
                "接在输出口（漏/集电极供电节点）对地之间时，既要阻隔已放大的高功率射频信号倒灌电源以维持输出驻波 S22，又要承载全部直流供电电流与大信号电压摆幅，必须严查饱和电流、直流压降与功率容量，防磁芯饱和导致感量骤降。"
                "带内残留感性导纳与低频谐振翻转边界直接参与输出偏置端接与包络阻抗控制。"
            ),
            "interstage": (
                "接在两级之间的偏置注入点（常配合级间隔直电容分别给前级输出与后级输入供电）时，扼流不足会直接分流前级放大后的信号、造成级间增益跌落与不平坦，且相邻两路馈电若 f_res 接近还易经公共电源轨引发级间寄生耦合与低频自激。"
                "其带内残留电抗与 f_res 以上的感性相移需一并纳入级间谐振与匹配网络协同优化。"
            ),
        },
        "keywords": [
            "bias", "choke", "rfc", "bypass", "feed", "shunt", "srf",
            "偏置", "扼流", "馈电", "旁路", "自谐振", "交流地",
        ],
    },
}


def explain_element_effects(query: str = "") -> dict:
    """Query the structured RF signal-path theory knowledge table.

    Supports exact card id lookup (e.g. ``"shunt_L"``, ``"bias_choke_shunt"``),
    empty query (returns all 12 cards), or free-text keyword search in English
    or Chinese.
    """
    raw = str(query or "").strip()
    available = list(ELEMENT_EFFECTS.keys())
    if not raw:
        return {
            "ok": True,
            "query": "",
            "count": len(ELEMENT_EFFECTS),
            "cards": [copy.deepcopy(c) for c in ELEMENT_EFFECTS.values()],
            "available_ids": available,
        }

    q_lower = raw.lower()
    # Exact ID match first
    for eid, card in ELEMENT_EFFECTS.items():
        if eid.lower() == q_lower:
            return {
                "ok": True,
                "query": raw,
                "count": 1,
                "cards": [copy.deepcopy(card)],
                "available_ids": available,
            }

    # Token-based relevance scoring over card fields
    tokens = [t for t in q_lower.replace(",", " ").replace(";", " ").split() if t]
    scored = []
    for idx, (eid, card) in enumerate(ELEMENT_EFFECTS.items()):
        haystack_parts = [
            eid.lower(),
            card["name"].lower(),
            card["placement"].lower(),
            card["dc_effect"].lower(),
            card["low_freq_effect"].lower(),
            card["high_freq_effect"].lower(),
            card["phase_effect"].lower(),
            card["signal_risk"].lower(),
            card.get("typical_use", "").lower(),
            " ".join(str(k).lower() for k in card.get("keywords", ())),
        ]
        haystack = " ".join(haystack_parts)
        score = 0
        if q_lower in haystack:
            score += 5
        if q_lower in eid.lower():
            score += 10
        for tok in tokens:
            if tok in eid.lower():
                score += 4
            elif tok in card["name"].lower():
                score += 3
            elif any(tok == kw.lower() for kw in card.get("keywords", ())):
                score += 3
            elif tok in haystack:
                score += 1
        if score > 0:
            scored.append((-score, idx, copy.deepcopy(card)))

    scored.sort(key=lambda item: (item[0], item[1]))
    matched = [item[2] for item in scored]
    out = {
        "ok": True,
        "query": raw,
        "count": len(matched),
        "cards": matched,
        "available_ids": available,
    }
    if not matched:
        out["note"] = (
            f"未找到与 {raw!r} 匹配的元件理论卡；可用 id：{', '.join(available)}"
        )
    return out


def explain_element_effects_handler(args: dict | None = None) -> dict:
    """Tool-handler wrapper for :func:`explain_element_effects`."""
    args = dict(args or {})
    return explain_element_effects(str(args.get("query") or args.get("element") or ""))


# ---------------------------------------------------------------------------
# 2. Band & IR Parsing Helpers (pure stdlib)
# ---------------------------------------------------------------------------

def _is_finite_number(v) -> bool:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    try:
        return math.isfinite(float(v))
    except (OverflowError, TypeError, ValueError):
        return False


def _normalize_band_hz(band) -> tuple[float, float]:
    """Accept flexible band dicts/tuples and return ``(f_low_hz, f_high_hz)``."""
    if isinstance(band, (list, tuple)) and len(band) == 2:
        a, b = band
        if _is_finite_number(a) and _is_finite_number(b):
            lo, hi = float(a), float(b)
            if lo > 0 and hi >= lo:
                return lo, hi
        raise ValueError(f"Invalid band tuple/list: {band!r}")

    if not isinstance(band, dict):
        raise ValueError(f"band must be a dict (e.g. {{'start_hz': ..., 'stop_hz': ...}}), got {band!r}")

    if "start_hz" in band and "stop_hz" in band:
        lo, hi = band["start_hz"], band["stop_hz"]
        if not (_is_finite_number(lo) and _is_finite_number(hi)):
            raise ValueError(f"Invalid start_hz/stop_hz in band: {band!r}")
        lo_f, hi_f = float(lo), float(hi)
    elif "f_low" in band and "f_high" in band:
        lo, hi = band["f_low"], band["f_high"]
        if not (_is_finite_number(lo) and _is_finite_number(hi)):
            raise ValueError(f"Invalid f_low/f_high in band: {band!r}")
        lo_f, hi_f = float(lo), float(hi)
    elif "f_start" in band and "f_stop" in band:
        lo, hi = band["f_start"], band["f_stop"]
        if not (_is_finite_number(lo) and _is_finite_number(hi)):
            raise ValueError(f"Invalid f_start/f_stop in band: {band!r}")
        lo_f, hi_f = float(lo), float(hi)
    elif "start" in band and "stop" in band:
        lo, hi = band["start"], band["stop"]
        if not (_is_finite_number(lo) and _is_finite_number(hi)):
            raise ValueError(f"Invalid start/stop in band: {band!r}")
        unit = str(band.get("unit") or "Hz").strip().lower()
        scale = _FREQ_UNIT_SCALE.get(unit)
        if scale is None:
            raise ValueError(f"Unknown frequency unit {band.get('unit')!r} in band")
        lo_f, hi_f = float(lo) * scale, float(hi) * scale
    else:
        raise ValueError(f"band must provide start_hz/stop_hz or start/stop/unit, got {band!r}")

    if not (lo_f > 0.0 and hi_f >= lo_f and math.isfinite(lo_f) and math.isfinite(hi_f)):
        raise ValueError(f"band requires 0 < f_low <= f_high, got [{lo_f}, {hi_f}] Hz")
    return lo_f, hi_f


def _extract_ir_view(ir: dict) -> tuple[list[dict], list[dict], dict | None]:
    """Extract normalized ports & elements even if connectivity fails ``validate_ir``.

    Returns ``(ports, elements, normalized_ir_or_none)``.
    Preserves optional ``role`` metadata from raw elements for feed-branch
    identification.
    """
    if not isinstance(ir, dict):
        raise ValueError(f"ir must be a dict, got {type(ir).__name__}")

    raw_roles = {}
    for el in ir.get("elements") or []:
        if isinstance(el, dict) and isinstance(el.get("id"), str) and el.get("role"):
            raw_roles[el["id"]] = str(el["role"])

    ok_ir, _problems = circuit_ir.validate_ir(ir)
    if ok_ir:
        norm = circuit_ir.normalize_ir(ir)
        elements = []
        for el in norm["elements"]:
            item = copy.deepcopy(el)
            if el["id"] in raw_roles:
                item["_role"] = raw_roles[el["id"]]
            elements.append(item)
        return list(norm["ports"]), elements, norm

    # Fallback parser for structurally valid but disconnected IRs
    ports = []
    for p in ir.get("ports") or []:
        if not isinstance(p, dict):
            continue
        num = circuit_ir._as_int(p.get("num"))
        node = circuit_ir._node_name(p.get("node"))
        if num is None or node is None:
            continue
        z0 = p.get("z0", circuit_ir.DEFAULT_Z0)
        z0_f = float(z0) if _is_finite_number(z0) and float(z0) > 0 else circuit_ir.DEFAULT_Z0
        ports.append({"num": num, "node": node, "z0": z0_f})
    ports.sort(key=lambda x: x["num"])

    elements = []
    for el in ir.get("elements") or []:
        if not isinstance(el, dict):
            continue
        eid = el.get("id")
        kind = el.get("kind")
        raw_nodes = el.get("nodes")
        if not isinstance(eid, str) or kind not in circuit_ir.KINDS or not isinstance(raw_nodes, list):
            continue
        nodes = [circuit_ir._node_name(n) for n in raw_nodes]
        if any(n is None for n in nodes):
            continue
        spec = circuit_ir.KINDS[kind]
        raw_params = el.get("params") or {}
        params = {}
        valid_params = True
        for pspec in spec["params"]:
            if pspec.name in raw_params:
                val = raw_params[pspec.name]
                if pspec.rule in ("pos", "nonneg", "finite"):
                    if not _is_finite_number(val):
                        valid_params = False
                        break
                    params[pspec.name] = float(val)
                else:
                    params[pspec.name] = val
            elif pspec.default is not circuit_ir._REQUIRED:
                params[pspec.name] = pspec.default
            else:
                valid_params = False
                break
        if not valid_params:
            continue
        item = {"id": eid, "kind": kind, "nodes": nodes, "params": params}
        if eid in raw_roles:
            item["_role"] = raw_roles[eid]
        elements.append(item)
    return ports, elements, None


# ---------------------------------------------------------------------------
# 3. Graph & Impedance Utilities
# ---------------------------------------------------------------------------

def _element_ng_pairs(el: dict) -> list[tuple[str, str]]:
    """Return undirected non-ground terminal pairs connected by ``el``."""
    kind = el["kind"]
    nodes = el["nodes"]
    pairs: list[tuple[str, str]] = []
    if kind in ("R", "L", "C", "TLIN", "S2P"):
        if len(nodes) >= 2 and nodes[0] != GROUND and nodes[1] != GROUND:
            pairs.append((nodes[0], nodes[1]))
    elif kind == "S1P":
        if len(nodes) == 2 and nodes[0] != GROUND and nodes[1] != GROUND:
            pairs.append((nodes[0], nodes[1]))
    elif kind in ("FET3", "BJT3"):
        for i, j in ((0, 1), (0, 2), (1, 2)):
            if nodes[i] != GROUND and nodes[j] != GROUND:
                pairs.append((nodes[i], nodes[j]))
    elif kind == "VCCS":
        # Signal flows from control terminals to output terminals
        for o in nodes[:2]:
            for c in nodes[2:]:
                if o != GROUND and c != GROUND and o != c:
                    pairs.append((o, c))
        if nodes[0] != GROUND and nodes[1] != GROUND:
            pairs.append((nodes[0], nodes[1]))
    return pairs


def _build_ng_adj(elements: list[dict], exclude_id: str | None = None,
                  exclude_ids: set[str] | None = None) -> dict[str, set[str]]:
    adj: dict[str, set[str]] = {}
    for el in elements:
        eid = el["id"]
        if eid == exclude_id or (exclude_ids and eid in exclude_ids):
            continue
        for a, b in _element_ng_pairs(el):
            adj.setdefault(a, set()).add(b)
            adj.setdefault(b, set()).add(a)
    return adj


def _is_connected(adj: dict[str, set[str]], start: str, target: str) -> bool:
    if start == target:
        return True
    visited = {start}
    q = deque([start])
    while q:
        u = q.popleft()
        for v in adj.get(u, ()):
            if v == target:
                return True
            if v not in visited:
                visited.add(v)
                q.append(v)
    return False


def _find_signal_nodes(ports: list[dict], elements: list[dict]) -> set[str]:
    """Identify core signal-path nodes by peeling non-port degree-1 shunt stubs."""
    port_nodes = {p["node"] for p in ports}
    adj = _build_ng_adj(elements)
    for pn in port_nodes:
        adj.setdefault(pn, set())

    # Iteratively peel non-port nodes with <= 1 unique non-ground neighbor
    active = set(adj.keys())
    changed = True
    while changed:
        changed = False
        to_remove = [
            n for n in active
            if n not in port_nodes and len(adj[n] & active) <= 1
        ]
        if to_remove:
            for n in to_remove:
                active.remove(n)
            changed = True
    return active | port_nodes


def _dc_path_exists(elements: list[dict], start: str, target: str) -> bool:
    """BFS over DC-conducting non-ground edges (R, L, TLIN; NOT C)."""
    adj: dict[str, set[str]] = {}
    for el in elements:
        kind = el["kind"]
        nodes = el["nodes"]
        if kind in ("R", "L", "TLIN"):
            a, b = nodes[0], nodes[1]
            if a != GROUND and b != GROUND:
                adj.setdefault(a, set()).add(b)
                adj.setdefault(b, set()).add(a)
        elif kind == "BJT3":
            # Base-emitter conducts DC through rpi; collector-emitter if gce > 0
            b_n, c_n, e_n = nodes
            if b_n != GROUND and e_n != GROUND:
                adj.setdefault(b_n, set()).add(e_n)
                adj.setdefault(e_n, set()).add(b_n)
            if el["params"].get("gce", 0.0) > 0 and c_n != GROUND and e_n != GROUND:
                adj.setdefault(c_n, set()).add(e_n)
                adj.setdefault(e_n, set()).add(c_n)
        elif kind == "FET3":
            if el["params"].get("gds", 0.0) > 0:
                d_n, s_n = nodes[1], nodes[2]
                if d_n != GROUND and s_n != GROUND:
                    adj.setdefault(d_n, set()).add(s_n)
                    adj.setdefault(s_n, set()).add(d_n)
    return _is_connected(adj, start, target)


def _elem_impedance(el: dict, freq_hz: float) -> complex | None:
    """Complex impedance Z(jω) of a 2-terminal R/L/C element."""
    kind = el["kind"]
    params = el["params"]
    w = _TWO_PI * freq_hz
    if kind == "R":
        return complex(float(params["R"]), 0.0)
    if kind == "L":
        return complex(float(params.get("R", 0.0)), w * float(params["L"]))
    if kind == "C":
        return complex(float(params.get("R", 0.0)), -1.0 / (w * float(params["C"])))
    return None


def _log_grid(f_low: float, f_high: float, n: int = 21) -> list[float]:
    if f_high <= f_low or n <= 1:
        return [f_low]
    lo = math.log(f_low)
    hi = math.log(f_high)
    return [math.exp(lo + (hi - lo) * i / (n - 1)) for i in range(n)]


def _looks_like_feed_branch(el_l: dict, el_c: dict, mid_node: str, n_ports: int) -> bool:
    """Heuristic distinguishing an explicit bias-feed choke+bypass from a generic 2-port notch."""
    if n_ports == 1:
        return True
    mid_low = mid_node.lower()
    if any(tok in mid_low for tok in _FEED_NODE_TOKENS):
        return True
    for el in (el_l, el_c):
        eid_low = el["id"].lower()
        role_low = str(el.get("_role") or "").lower()
        if any(tok in eid_low for tok in ("rfc", "choke", "bias", "feed", "bypass")):
            return True
        if role_low in _FEED_ROLE_TOKENS:
            return True
    return False


def _fmt_hz(hz: float) -> str:
    if hz >= 1e9:
        return f"{hz / 1e9:.4g} GHz"
    if hz >= 1e6:
        return f"{hz / 1e6:.4g} MHz"
    if hz >= 1e3:
        return f"{hz / 1e3:.4g} kHz"
    return f"{hz:.4g} Hz"


# ---------------------------------------------------------------------------
# 4. Main Executable Invariant Checker
# ---------------------------------------------------------------------------

def check_invariants(
    ir: dict,
    band: dict,
    *,
    z0: float = 50.0,
    require_dc_path: bool = False,
    check_srf: bool = True,
    active_stability: bool = False,
    freqs_hz: list | None = None,
) -> dict:
    """Run executable RF signal-path invariants on a linear circuit IR.

    Returns::

        {
            "ok": bool,                           # True iff no blocking violations
            "severity": "pass" | "warn" | "block",
            "violations": [...],                  # severity == "block"
            "warnings": [...],                    # severity == "warn"
            "checked_rules": [...],
            "dc_path_connected": bool | None,
            "band_hz": [f_low_hz, f_high_hz],
        }

    Each entry in ``violations`` / ``warnings`` has keys:
    ``rule``, ``severity``, ``elements``, ``message``, ``measured``, ``limit``.
    """
    f_low, f_high = _normalize_band_hz(band)
    if not _is_finite_number(z0) or float(z0) <= 0.0:
        raise ValueError(f"z0 must be a positive finite number, got {z0!r}")
    z0 = float(z0)

    ports, elements, norm_ir = _extract_ir_view(ir)
    if not ports:
        raise ValueError("IR must define at least 1 valid port")

    violations: list[dict] = []
    warnings: list[dict] = []
    checked_rules: list[str] = []

    def add_issue(rule: str, severity: str, elems: list[str], message: str,
                  measured, limit) -> None:
        item = {
            "rule": rule,
            "severity": severity,
            "elements": list(elems),
            "message": message,
            "measured": measured,
            "limit": limit,
        }
        if severity == "block":
            violations.append(item)
        else:
            warnings.append(item)

    n_ports = len(ports)
    p1_node = ports[0]["node"]
    p2_node = ports[1]["node"] if n_ports >= 2 else None
    ng_adj = _build_ng_adj(elements)
    connected_p1_p2 = False

    # ---- Rule 1: signal_path_connectivity (BLOCK for >=2-port) ------------
    if n_ports >= 2 and p2_node is not None:
        checked_rules.append("signal_path_connectivity")
        connected_p1_p2 = _is_connected(ng_adj, p1_node, p2_node)
        if not connected_p1_p2:
            add_issue(
                "signal_path_connectivity",
                "block",
                [],
                f"二端口电路 Port 1 ({p1_node}) 与 Port 2 ({p2_node}) 之间不存在非地信号通路（信号链路断开，S21 恒为 0）",
                False,
                True,
            )

    signal_nodes = _find_signal_nodes(ports, elements)
    # Build incident element map per node
    node_elems: dict[str, list[dict]] = {}
    for el in elements:
        for n in set(el["nodes"]):
            node_elems.setdefault(n, []).append(el)

    # ---- Rule 2: shunt_high_impedance_in_band (BLOCK / WARN) --------------
    checked_rules.append("shunt_high_impedance_in_band")
    shunt_min_limit = 0.2 * z0

    # (2a) Direct shunt elements: (sig_node -> "0") grouped by sig_node
    direct_shunts_by_node: dict[str, list[dict]] = {}
    for el in elements:
        if el["kind"] not in ("R", "L", "C"):
            continue
        a, b = el["nodes"][0], el["nodes"][1]
        if a == GROUND and b in signal_nodes:
            direct_shunts_by_node.setdefault(b, []).append(el)
        elif b == GROUND and a in signal_nodes:
            direct_shunts_by_node.setdefault(a, []).append(el)

    band_grid = _log_grid(f_low, f_high, 21)

    for snode, shunts in direct_shunts_by_node.items():
        if len(shunts) == 1:
            el = shunts[0]
            kind, eid, params = el["kind"], el["id"], el["params"]
            if kind == "R":
                r_val = float(params["R"])
                if r_val < shunt_min_limit:
                    add_issue(
                        "shunt_high_impedance_in_band",
                        "block",
                        [eid],
                        f"低阻并联接地（{eid}={r_val:.4g} Ω < {shunt_min_limit:.4g} Ω）严重分流信号，信号难以进入后级",
                        round(r_val, 6),
                        round(shunt_min_limit, 6),
                    )
            elif kind == "L":
                z_low = abs(_elem_impedance(el, f_low))
                if z_low < shunt_min_limit:
                    add_issue(
                        "shunt_high_impedance_in_band",
                        "block",
                        [eid],
                        f"并联小电感 {eid} 在低端 {_fmt_hz(f_low)} 感抗仅 {z_low:.4g} Ω（< {shunt_min_limit:.4g} Ω），将低频射频信号短路分流到地",
                        round(z_low, 6),
                        round(shunt_min_limit, 6),
                    )
            elif kind == "C":
                z_high = abs(_elem_impedance(el, f_high))
                if z_high < shunt_min_limit:
                    add_issue(
                        "shunt_high_impedance_in_band",
                        "block",
                        [eid],
                        f"并联大电容 {eid} 在高端 {_fmt_hz(f_high)} 容抗仅 {z_high:.4g} Ω（< {shunt_min_limit:.4g} Ω），将高频射频信号旁路短路到地",
                        round(z_high, 6),
                        round(shunt_min_limit, 6),
                    )
        else:
            # Multiple elements directly in parallel from snode -> "0"
            eids = [e["id"] for e in shunts]
            # Check if any parallel R alone forces < 0.2*z0
            r_shunts = [e for e in shunts if e["kind"] == "R"]
            if r_shunts:
                g_r = sum(1.0 / float(e["params"]["R"]) for e in r_shunts)
                r_eq = 1.0 / g_r
                if r_eq < shunt_min_limit:
                    add_issue(
                        "shunt_high_impedance_in_band",
                        "block",
                        [e["id"] for e in r_shunts],
                        f"并联接地电阻组合等效阻值 {r_eq:.4g} Ω < {shunt_min_limit:.4g} Ω，低阻并联接地严重分流信号",
                        round(r_eq, 6),
                        round(shunt_min_limit, 6),
                    )
                    continue

            # Evaluate combined parallel impedance across band (+ resonance if L||C)
            eval_fs = list(band_grid)
            ls = [e for e in shunts if e["kind"] == "L"]
            cs = [e for e in shunts if e["kind"] == "C"]
            if ls and cs:
                l_eq = 1.0 / sum(1.0 / float(e["params"]["L"]) for e in ls)
                c_eq = sum(float(e["params"]["C"]) for e in cs)
                f_res = 1.0 / (_TWO_PI * math.sqrt(l_eq * c_eq))
                if f_low <= f_res <= f_high:
                    eval_fs.append(f_res)

            z_mags = []
            for f in eval_fs:
                y_tot = 0j
                for e in shunts:
                    ze = _elem_impedance(e, f)
                    if ze is not None and abs(ze) > 0:
                        y_tot += 1.0 / ze
                z_mags.append(math.inf if abs(y_tot) == 0 else 1.0 / abs(y_tot))

            z_min = min(z_mags)
            z_max = max(z_mags)
            if z_max < shunt_min_limit:
                add_issue(
                    "shunt_high_impedance_in_band",
                    "block",
                    eids,
                    f"节点 {snode} 并联对地组合（{','.join(eids)}）全带最大阻抗仅 {z_max:.4g} Ω（< {shunt_min_limit:.4g} Ω），全带分流短路信号",
                    round(z_max, 6),
                    round(shunt_min_limit, 6),
                )
            elif z_min < shunt_min_limit and not (ls and cs):
                # Same-sign parallel bundle (e.g. C||C or L||L) shorting a band edge
                add_issue(
                    "shunt_high_impedance_in_band",
                    "block",
                    eids,
                    f"节点 {snode} 并联对地组合（{','.join(eids)}）带内最低阻抗 {z_min:.4g} Ω < {shunt_min_limit:.4g} Ω，严重分流信号",
                    round(z_min, 6),
                    round(shunt_min_limit, 6),
                )
            elif z_min < shunt_min_limit and ls and cs:
                add_issue(
                    "shunt_high_impedance_in_band",
                    "warn",
                    eids,
                    f"并联 LC 槽路（{','.join(eids)}）在频段边缘阻抗跌至 {z_min:.4g} Ω < {shunt_min_limit:.4g} Ω（带边旁路较重）",
                    round(z_min, 6),
                    round(shunt_min_limit, 6),
                )

    # (2b) Hanging 2-element shunt branches: sig_node -- E1 -- mid_node -- E2 -- "0"
    # Collect feed candidates simultaneously for Rule 5 (`feed_resonance_below_band`)
    feed_branches: list[tuple[str, dict, dict, str]] = []  # (sig_node, el_l, el_c, mid_node)

    for mid_node, inc in node_elems.items():
        if mid_node == GROUND or mid_node in signal_nodes:
            continue
        if len(inc) != 2:
            continue
        e1, e2 = inc[0], inc[1]
        if e1["kind"] not in ("R", "L", "C") or e2["kind"] not in ("R", "L", "C"):
            continue
        other1 = e1["nodes"][1] if e1["nodes"][0] == mid_node else e1["nodes"][0]
        other2 = e2["nodes"][1] if e2["nodes"][0] == mid_node else e2["nodes"][0]
        if other1 in signal_nodes and other2 == GROUND:
            sig_node, top_el, bot_el = other1, e1, e2
        elif other2 in signal_nodes and other1 == GROUND:
            sig_node, top_el, bot_el = other2, e2, e1
        else:
            continue

        pair_ids = [top_el["id"], bot_el["id"]]
        kinds = {top_el["kind"], bot_el["kind"]}

        if kinds == {"L", "C"}:
            el_l = top_el if top_el["kind"] == "L" else bot_el
            el_c = bot_el if top_el["kind"] == "L" else top_el
            l_val = float(el_l["params"]["L"])
            c_val = float(el_c["params"]["C"])
            f_res = 1.0 / (_TWO_PI * math.sqrt(l_val * c_val))
            # Track L(sig->mid) + C(mid->0) for feed_resonance_below_band
            if top_el["kind"] == "L" and bot_el["kind"] == "C":
                feed_branches.append((sig_node, el_l, el_c, mid_node))

            z_low = abs(_elem_impedance(el_l, f_low) + _elem_impedance(el_c, f_low))
            z_high = abs(_elem_impedance(el_l, f_high) + _elem_impedance(el_c, f_high))
            z_band = [abs(_elem_impedance(el_l, f) + _elem_impedance(el_c, f)) for f in band_grid]
            z_min_b = min(z_band)
            z_max_b = max(z_band)

            if f_low <= f_res <= f_high:
                if max(z_low, z_high, z_max_b) < shunt_min_limit:
                    add_issue(
                        "shunt_high_impedance_in_band",
                        "block",
                        pair_ids,
                        f"并联串联 LC 支路（{','.join(pair_ids)}）谐振在 {_fmt_hz(f_res)} 且全带阻抗均 < {shunt_min_limit:.4g} Ω，全带短路分流信号",
                        round(z_max_b, 6),
                        round(shunt_min_limit, 6),
                    )
                else:
                    # Resonant notch inside band — warn unless feed check escalates to block
                    if not (top_el["kind"] == "L" and _looks_like_feed_branch(el_l, el_c, mid_node, n_ports)):
                        add_issue(
                            "shunt_high_impedance_in_band",
                            "warn",
                            pair_ids,
                            f"并联串联 LC 支路（{','.join(pair_ids)}）在带内 {_fmt_hz(f_res)} 处串联谐振形成陷波（若非刻意设计的陷波，会分流该频点信号）",
                            round(f_res, 2),
                            [round(f_low, 2), round(f_high, 2)],
                        )
            else:
                if z_min_b < shunt_min_limit:
                    add_issue(
                        "shunt_high_impedance_in_band",
                        "block",
                        pair_ids,
                        f"并联串联 LC 支路（{','.join(pair_ids)}）在带内最低阻抗 {z_min_b:.4g} Ω < {shunt_min_limit:.4g} Ω，严重分流信号",
                        round(z_min_b, 6),
                        round(shunt_min_limit, 6),
                    )
        else:
            # LR, RC, LL, CC, RR series branch to ground
            z_band = [abs(_elem_impedance(top_el, f) + _elem_impedance(bot_el, f)) for f in band_grid]
            z_min_b = min(z_band)
            if z_min_b < shunt_min_limit:
                add_issue(
                    "shunt_high_impedance_in_band",
                    "block",
                    pair_ids,
                    f"并联接地支路（{','.join(pair_ids)}）带内最低阻抗 {z_min_b:.4g} Ω < {shunt_min_limit:.4g} Ω，严重分流衰减信号",
                    round(z_min_b, 6),
                    round(shunt_min_limit, 6),
                )

    # ---- Rule 3: series_low_impedance_in_band (BLOCK / WARN) --------------
    if n_ports >= 2 and p2_node is not None and connected_p1_p2:
        checked_rules.append("series_low_impedance_in_band")
        series_react_limit = 20.0 * z0
        series_r_block_limit = 10.0 * z0
        series_r_warn_limit = 5.0 * z0

        # Identify single-element bridge (cut-set) elements separating P1 from P2
        cut_elements: list[dict] = []
        for el in elements:
            if el["kind"] not in ("R", "L", "C"):
                continue
            a, b = el["nodes"][0], el["nodes"][1]
            if a == GROUND or b == GROUND:
                continue
            adj_without = _build_ng_adj(elements, exclude_id=el["id"])
            if not _is_connected(adj_without, p1_node, p2_node):
                cut_elements.append(el)

        # Detect pure series L-C pairs on cut-set (connected via degree-2 internal node with no shunt)
        paired_lc_ids: set[str] = set()
        cut_by_id = {e["id"]: e for e in cut_elements}
        for mid_node, inc in node_elems.items():
            if mid_node == GROUND or mid_node in (p1_node, p2_node):
                continue
            if len(inc) == 2 and all(e["id"] in cut_by_id for e in inc):
                kinds = {inc[0]["kind"], inc[1]["kind"]}
                if kinds == {"L", "C"}:
                    el_l = inc[0] if inc[0]["kind"] == "L" else inc[1]
                    el_c = inc[1] if inc[0]["kind"] == "L" else inc[0]
                    paired_lc_ids.add(el_l["id"])
                    paired_lc_ids.add(el_c["id"])
                    f_res = 1.0 / (_TWO_PI * math.sqrt(float(el_l["params"]["L"]) * float(el_c["params"]["C"])))
                    eval_fs = list(band_grid)
                    if f_low <= f_res <= f_high:
                        eval_fs.append(f_res)
                    z_vals = [abs(_elem_impedance(el_l, f) + _elem_impedance(el_c, f)) for f in eval_fs]
                    z_min_s = min(z_vals)
                    if z_min_s > series_react_limit:
                        add_issue(
                            "series_low_impedance_in_band",
                            "block",
                            [el_l["id"], el_c["id"]],
                            f"串联 LC 臂（{el_l['id']},{el_c['id']}）全带最低阻抗 {z_min_s:.4g} Ω > {series_react_limit:.4g} Ω，阻断信号进入后级",
                            round(z_min_s, 6),
                            round(series_react_limit, 6),
                        )

        for el in cut_elements:
            eid, kind, params = el["id"], el["kind"], el["params"]
            if eid in paired_lc_ids:
                continue
            if kind == "L":
                # 串联电感的阻抗随频率单调增大：最不利的是带内高端，只看低端会漏掉
                # "低端直通、高端把信号压死"的结构（2026-11-30 复审）。两个带边取最差。
                z_low = abs(_elem_impedance(el, f_low))
                z_high = abs(_elem_impedance(el, f_high))
                z_worst = max(z_low, z_high)
                if z_worst > series_react_limit:
                    worst_hz = f_high if z_high >= z_low else f_low
                    add_issue(
                        "series_low_impedance_in_band",
                        "block",
                        [eid],
                        f"串联大电感 {eid} 在 {_fmt_hz(worst_hz)} 处感抗高达 {z_worst:.4g} Ω"
                        f"（> {series_react_limit:.4g} Ω；带边两端取最差），在带内呈高阻，阻断信号进入后级",
                        round(z_worst, 6),
                        round(series_react_limit, 6),
                    )
            elif kind == "C":
                # 串联电容的容抗随频率降低而增大：最不利的是带内低端。
                z_low = abs(_elem_impedance(el, f_low))
                z_high = abs(_elem_impedance(el, f_high))
                z_worst = max(z_low, z_high)
                if z_worst > series_react_limit:
                    worst_hz = f_low if z_low >= z_high else f_high
                    add_issue(
                        "series_low_impedance_in_band",
                        "block",
                        [eid],
                        f"串联极小电容 {eid} 在 {_fmt_hz(worst_hz)} 处容抗高达 {z_worst:.4g} Ω"
                        f"（> {series_react_limit:.4g} Ω；带边两端取最差），在带内呈高阻，阻断信号进入后级",
                        round(z_worst, 6),
                        round(series_react_limit, 6),
                    )
            elif kind == "R":
                r_val = float(params["R"])
                if r_val > series_r_block_limit:
                    add_issue(
                        "series_low_impedance_in_band",
                        "block",
                        [eid],
                        f"串联过大电阻 {eid}={r_val:.4g} Ω（> {series_r_block_limit:.4g} Ω）导致严重插损，阻断信号进入后级",
                        round(r_val, 6),
                        round(series_r_block_limit, 6),
                    )
                elif r_val > series_r_warn_limit:
                    add_issue(
                        "series_low_impedance_in_band",
                        "warn",
                        [eid],
                        f"串联电阻 {eid}={r_val:.4g} Ω 偏大（> {series_r_warn_limit:.4g} Ω），会引入较大插入损耗",
                        round(r_val, 6),
                        round(series_r_warn_limit, 6),
                    )

        # Also check parallel bundles (e.g. L||C series notch) whose removal disconnects P1-P2
        par_bundles: dict[tuple[str, str], list[dict]] = {}
        for el in elements:
            if el["kind"] not in ("R", "L", "C"):
                continue
            a, b = el["nodes"][0], el["nodes"][1]
            if a == GROUND or b == GROUND:
                continue
            key = (a, b) if a < b else (b, a)
            par_bundles.setdefault(key, []).append(el)

        for _pair, bundle in par_bundles.items():
            if len(bundle) < 2:
                continue
            b_ids = {e["id"] for e in bundle}
            adj_without = _build_ng_adj(elements, exclude_ids=b_ids)
            if _is_connected(adj_without, p1_node, p2_node):
                continue
            z_vals = []
            for f in band_grid:
                y_tot = 0j
                for e in bundle:
                    ze = _elem_impedance(e, f)
                    if ze is not None and abs(ze) > 0:
                        y_tot += 1.0 / ze
                z_vals.append(math.inf if abs(y_tot) == 0 else 1.0 / abs(y_tot))
            z_min_p = min(z_vals)
            if z_min_p > series_react_limit:
                eids = [e["id"] for e in bundle]
                add_issue(
                    "series_low_impedance_in_band",
                    "block",
                    eids,
                    f"串联并联组合（{','.join(eids)}）全带最低阻抗 {z_min_p:.4g} Ω > {series_react_limit:.4g} Ω，全带阻断信号",
                    round(z_min_p, 6),
                    round(series_react_limit, 6),
                )

    # ---- Rule 4: dc_path_continuity (BLOCK if require_dc_path else info) --
    dc_path_connected: bool | None = None
    if n_ports >= 2 and p2_node is not None:
        checked_rules.append("dc_path_continuity")
        dc_path_connected = _dc_path_exists(elements, p1_node, p2_node)
        if require_dc_path and not dc_path_connected:
            blocking_caps = [
                el["id"] for el in elements
                if el["kind"] == "C" and GROUND not in el["nodes"]
            ]
            add_issue(
                "dc_path_continuity",
                "block",
                blocking_caps,
                f"要求直流直通，但 Port 1 ({p1_node}) 到 Port 2 ({p2_node}) 之间不存在直流导通路径（被隔直电容或开路阻断）",
                False,
                True,
            )

    # ---- Rule 5: feed_resonance_below_band (WARN / BLOCK) -----------------
    checked_rules.append("feed_resonance_below_band")
    feed_xl_limit = 3.0 * z0
    for sig_node, el_l, el_c, mid_node in feed_branches:
        l_val = float(el_l["params"]["L"])
        c_val = float(el_c["params"]["C"])
        f_res = 1.0 / (_TWO_PI * math.sqrt(l_val * c_val))
        xl_low = _TWO_PI * f_low * l_val
        is_explicit_feed = _looks_like_feed_branch(el_l, el_c, mid_node, n_ports)
        pair_ids = [el_l["id"], el_c["id"]]

        if is_explicit_feed:
            if f_res >= f_low:
                sev = "block" if f_low <= f_res <= f_high else "warn"
                add_issue(
                    "feed_resonance_below_band",
                    sev,
                    pair_ids,
                    f"馈电支路（{el_l['id']}+{el_c['id']} @ {mid_node}）串联谐振频率 {_fmt_hz(f_res)} "
                    f"不低于频段低端 {_fmt_hz(f_low)}，会导致带内信号被馈电网络旁路短路",
                    round(f_res, 2),
                    round(f_low, 2),
                )
            elif f_res > f_low / 10.0:
                # 计划口径：馈电谐振应低于频带下限的十分之一（留足 ten 倍隔离）。
                # 介于 1/10 与 1 倍之间：带内还不到短路程度，但隔离裕量不足，先提醒。
                add_issue(
                    "feed_resonance_below_band",
                    "warn",
                    pair_ids,
                    f"馈电支路（{el_l['id']}+{el_c['id']} @ {mid_node}）串联谐振频率 {_fmt_hz(f_res)} "
                    f"未低于频段低端 {_fmt_hz(f_low)} 的十分之一（{_fmt_hz(f_low / 10.0)}），"
                    "隔离裕量不足，建议减小 C_bypass 或增大 L_rfc",
                    round(f_res, 2),
                    round(f_low / 10.0, 2),
                )
            if xl_low < feed_xl_limit:
                sev = "block" if xl_low < 0.5 * z0 else "warn"
                add_issue(
                    "feed_resonance_below_band",
                    sev,
                    [el_l["id"]],
                    f"馈电扼流电感 {el_l['id']} 在频段低端 {_fmt_hz(f_low)} 感抗 |XL|={xl_low:.4g} Ω "
                    f"< 3·Z0（{feed_xl_limit:.4g} Ω），射频隔离不足",
                    round(xl_low, 6),
                    round(feed_xl_limit, 6),
                )
        else:
            # Generic 2-port L(sig->mid)-C(mid->0): if f_res < f_low it's acting in the
            # inductive choke regime, so check |XL(f_low)| >= 3*z0; if f_res is inside band
            # it was already warned in shunt_high_impedance_in_band (and flag feed_resonance warn)
            if f_res < f_low and xl_low < feed_xl_limit:
                add_issue(
                    "feed_resonance_below_band",
                    "warn",
                    pair_ids,
                    f"并联 L-C 支路（{el_l['id']}+{el_c['id']}）谐振在带下 {_fmt_hz(f_res)}，"
                    f"但在频段低端 |XL|={xl_low:.4g} Ω < 3·Z0（{feed_xl_limit:.4g} Ω），对主通道存在加载",
                    round(xl_low, 6),
                    round(feed_xl_limit, 6),
                )

    # ---- Rule 6: self_resonance_above_band (WARN) -------------------------
    if check_srf:
        checked_rules.append("self_resonance_above_band")
        f_high_ghz = f_high / 1e9
        for el in elements:
            kind, eid, params = el["kind"], el["id"], el["params"]
            if kind == "L":
                l_nh = float(params["L"]) * 1e9
                product = l_nh * (f_high_ghz ** 2)
                if product > 120.0 or (l_nh > 500.0 and f_high_ghz > 1.0):
                    add_issue(
                        "self_resonance_above_band",
                        "warn",
                        [eid],
                        f"电感 {eid}={l_nh:.4g} nH 在最高频率 {f_high_ghz:.4g} GHz 处存在自谐振风险"
                        f"（L_nH·f_GHz² = {product:.1f} > 120），贴片电感寄生电容可能使 SRF 落入工作频段",
                        {"L_nH": round(l_nh, 4), "f_high_GHz": round(f_high_ghz, 4), "L_f2": round(product, 2)},
                        120.0,
                    )
            elif kind == "C":
                c_pf = float(params["C"]) * 1e12
                product = c_pf * (f_high_ghz ** 2)
                if (c_pf > 1000.0 and f_high_ghz > 2.0) or product > 4000.0:
                    add_issue(
                        "self_resonance_above_band",
                        "warn",
                        [eid],
                        f"电容 {eid}={c_pf:.4g} pF 在最高频率 {f_high_ghz:.4g} GHz 处存在自谐振风险"
                        f"（大电容寄生电感 ESL 可能使 SRF 低于工作频段高端）",
                        {"C_pF": round(c_pf, 4), "f_high_GHz": round(f_high_ghz, 4), "C_f2": round(product, 2)},
                        4000.0,
                    )

    # ---- Rule 7: stability_k_gt_1 (BLOCK when active_stability=True) ------
    if active_stability and n_ports == 2 and norm_ir is not None:
        checked_rules.append("stability_k_gt_1")
        import linsolve  # Lazy import so module stays pure stdlib by default

        if freqs_hz is not None and len(freqs_hz) > 0:
            grid = [float(f) for f in freqs_hz]
        else:
            grid = _log_grid(f_low, f_high, 51)
        res = linsolve.solve(norm_ir, grid, on_singular="nan")
        stab = linsolve.stability(res["S"])
        k_vals = [float(v) for v in stab["K"].real.tolist() if math.isfinite(float(v))]
        mu_vals = [float(v) for v in stab["mu"].real.tolist() if math.isfinite(float(v))]
        d_vals = [float(v) for v in stab["delta_abs"].real.tolist() if math.isfinite(float(v))]

        k_min = min(k_vals) if k_vals else None
        mu_min = min(mu_vals) if mu_vals else None
        d_max = max(d_vals) if d_vals else None

        unstable = (
            (k_min is not None and k_min < 1.0 - 1e-6)
            or (mu_min is not None and mu_min < 1.0 - 1e-6)
        )
        if unstable:
            active_eids = [
                el["id"] for el in elements
                if el["kind"] in ("FET3", "BJT3", "VCCS", "S2P")
            ] or [el["id"] for el in elements]
            add_issue(
                "stability_k_gt_1",
                "block",
                active_eids,
                f"二端口网络在频段内不满足无条件稳定条件（K_min={k_min}, mu_min={mu_min} < 1.0），存在自激振荡风险",
                {
                    "K_min": round(k_min, 4) if k_min is not None else None,
                    "mu_min": round(mu_min, 4) if mu_min is not None else None,
                    "delta_abs_max": round(d_max, 4) if d_max is not None else None,
                },
                {"K_min": 1.0, "mu_min": 1.0},
            )

    if violations:
        severity = "block"
    elif warnings:
        severity = "warn"
    else:
        severity = "pass"

    return {
        "ok": len(violations) == 0,
        "severity": severity,
        "violations": violations,
        "warnings": warnings,
        "checked_rules": checked_rules,
        "dc_path_connected": dc_path_connected,
        "band_hz": [f_low, f_high],
    }


def check_invariants_handler(args: dict | None = None) -> dict:
    """Tool-handler wrapper for :func:`check_invariants`.

    接受 ``circuit``（或 ``ir``）**或** ``topology_id``（+ 可选 ``values`` /
    ``include_learned``，按拓扑库实例化后检查）——与工具 schema 的声明一致
    （2026-11-30 复审：此前 schema 写了 topology_id 但实现只认 circuit）。
    """
    args = dict(args or {})
    ir = args.get("circuit") or args.get("ir")
    topology_id = str(args.get("topology_id") or "").strip()
    band = args.get("band")
    if ir is None and not topology_id:
        return {"error": "Missing required parameter: circuit (or ir, or topology_id)"}
    if ir is not None and topology_id:
        return {"error": "Provide exactly one of 'circuit' (or 'ir') and 'topology_id'"}
    if band is None:
        return {"error": "Missing required parameter: band"}
    try:
        if topology_id:
            import topology_lib

            lib = topology_lib.load_library(
                include_learned=bool(args.get("include_learned", True)))
            entry = topology_lib.get(topology_id, library=lib)
            ir = topology_lib.instantiate(entry, args.get("values"))
        return check_invariants(
            ir,
            band,
            z0=float(args.get("z0", 50.0)),
            require_dc_path=bool(args.get("require_dc_path", False)),
            check_srf=bool(args.get("check_srf", True)),
            active_stability=bool(args.get("active_stability", False)),
            freqs_hz=args.get("freqs_hz"),
        )
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}
