"""Tool schemas exposed to the LLM, and dispatch to the ADS-side tool server.

The addon inside ADS runs a localhost HTTP executor (addon/ads_agent/toolserver.py);
this module forwards named tool calls to it and returns JSON results.

令牌由 ads_auth.py 统一提供（每次调用现取，令牌轮换后无需重启后端）。
注意：令牌只放在请求头里，绝不写进日志或结果 —— 日志记的是工具名、参数和耗时。
"""

import json
import time
import urllib.error
import urllib.request

import ads_auth
import adslog
import instance
import datasheet_models
import datasheet_curves
import device_models
from config import ads_base_url

log = adslog.get("backend.tools")

# 本机回环请求必须**绕过 HTTP 代理**：企业网络 / 沙箱环境常设 HTTP_PROXY，
# urllib 会连 127.0.0.1 的请求也发给代理，于是"工具服务明明在跑"却报连不上。
_LOOPBACK = urllib.request.build_opener(urllib.request.ProxyHandler({}))

#: 工具服务身份校验结果缓存：{url: (monotonic 时间, verdict)}。
#: 每次工具调用都多打一个 /health 太浪费；但**不校验**就等于把带令牌的请求
#: 发给了端口上碰巧坐着的任何程序。折中：每个 url 最多 30s 校验一次，
#: 连接层面一出错立刻作废缓存（下次调用重新判定）。
_TOOLSERVER_VERDICT: dict[str, tuple[float, dict]] = {}
_VERDICT_TTL = 30.0


def _verify_toolserver(cfg: dict) -> None:
    """确认 ``[ads]`` 配的端口上确实是**本插件、本次安装**的工具服务。

    改造前这里只看"请求发得出去"，于是端口被别的程序（或另一份安装、
    另一个 ADS 实例）占用时，后端会一直发带令牌的 /execute，对方回 401/404，
    用户看到的是"无法连接 ADS 端工具服务"这种指向错误的提示。
    """
    url = ads_base_url(cfg)
    now = time.monotonic()
    cached = _TOOLSERVER_VERDICT.get(url)
    if cached and now - cached[0] < _VERDICT_TTL:
        verdict = cached[1]
    else:
        verdict = instance.evaluate(instance.probe(url, timeout=2.0), "toolserver")
        _TOOLSERVER_VERDICT[url] = (now, verdict)

    if verdict.get("usable"):
        return
    _TOOLSERVER_VERDICT.pop(url, None)  # 判定不可用就别缓存
    ident = verdict.get("identity") or {}
    reason = verdict.get("reason")
    # 顺序很重要：instance.evaluate 会给"另一份安装"也打上 conflict 标记，
    # 泛化的冲突分支必须先让位给具体的 reason，否则最该看到的那句话会被吞掉。
    if reason == "unreachable":
        detail = str(verdict.get("detail") or "")
        if "timed out" in detail.lower() or "timeouterror" in detail.lower():
            raise AdsToolError(
                f"ADS 工具服务健康检查超时（{url}）；这不等于 ADS 未启动。"
                "请检查是否有多个 ADS 实例占用同一端口、工具服务或 ADS 是否无响应，"
                "并核对 ADS 插件与后端使用的配置及端口。健康检查未派发工具，不要据此重复先前作业。"
            )
        raise AdsToolError(
            "无法连接 ADS 端工具服务 "
            f"({url})。请确认：1) ADS 2027 已启动；2) 已安装并启用 ADS Agent 插件"
            "（Tools > ADS Agent）；3) 面板打开过一次；4) 插件与后端使用同一配置及端口。"
            "也请检查是否有多个 ADS 实例竞争该端口。"
        )
    if reason in ("foreign_install", "no_install_id"):
        raise AdsToolError(
            f"{url} 上是**另一份 ADS Agent 安装**（或无法确认归属）的工具服务："
            f"{verdict.get('detail')}（对方 install_id="
            f"{ident.get('install_id') or '未知'}，本机 install_id="
            f"{instance.paths.install_id()}）。请先退出那一个 ADS，"
            "或统一使用同一份安装。"
        )
    if reason == "protocol_mismatch":
        raise AdsToolError(
            f"{url} 上的 ADS 端插件协议版本为 {ident.get('protocol')}，"
            f"后端为 {instance.paths.PROTOCOL_VERSION}，两者不匹配（多半是插件与"
            "后端不是同一版本）。请用同一份安装重装/重启后再试。"
        )
    if verdict.get("conflict") or reason in ("foreign_service", "wrong_service"):
        raise AdsToolError(
            f"{url} 上的服务不是本插件：{verdict.get('detail')}。"
            "请检查 config.ini 的 [ads] port 是否与 ADS 端插件一致；"
            "若端口被别的程序占用，改成一个空闲端口后重启 ADS 与后端。"
        )
    raise AdsToolError(
        f"{url} 上的服务无法确认是本次安装的 ADS Agent 工具服务"
        f"（{verdict.get('detail') or reason}）。为避免把指令发给错误的实例，已停止调用。"
    )


# ---------------------------------------------------------------------------
# OpenAI function-calling schemas (what the LLM sees)
# ---------------------------------------------------------------------------

# Single source for model/simulation calling behavior: system prompt + schemas.
SIMULATION_CALL_RULES = {
    "dependencies": (
        "【按包验证模型依赖】挂库可见、DEFINE/ASSIGN、原生列表打开均不等于可仿真。"
        "逐包核查原厂 Include、encode.net/models.net、#uselib/#load、ADSlibconfig、"
        "编码 .library、AEL/Verilog-A 与数据文件；确认各路径属于当前工作区对应包且文件存在。"
        "先读当前设计与实际生成网表，不能把历史失败记录当作当前状态。优先使用包内真实的原厂 Include，"
        "已有有效入口不得重复添加；逐包递归核对 include 与编码名称映射，不能只验证其中一个包。"
        "缺少 DESIGNKIT 注册本身不是失败根因的充分证据，按包要求和实际网表判断；"
        "不要修改全局 Favorite/ADSlibconfig 或跨工作区借用映射来掩盖依赖问题。"
    ),
    "environment": (
        "【仿真启动与错误分层】3221225781/0xC0000135 表示 DLL 加载失败，"
        "先查启动环境与 DLL 搜索路径，不能直接归因于缺 include；undefined model/"
        "编码库不可解析再查模型依赖。重写 SDK _execute 时必须继承 SDK self._env 的副本，"
        "再合并显式 env、extra_env 与本次工作区映射，保留 SDK PATH/HPEESOF_DIR 等设置"
        "及 Python/Qt 环境清理；extra_env 不是完整环境。仅对子进程注入映射，不污染宿主环境。"
        "修复后经标准 run_simulation 重跑并读取本次日志，不用旧数据集宣称修复成功。"
    ),
    "api": (
        "【参数按实际 API】先查元件参数定义、复合类型及方法签名，再赋值；TypeError 后"
        "根据签名修正，不能反复猜参数。ads_simulation:NetlistInclude 的相关参数是"
        "IncludePath、IncludeFiles、UsePreprocessor，不是 File；IncludePath 是复合类型，"
        "需按实际 API 传字符串序列，不能当普通字符串赋值。已有原厂 Include 时优先复用"
        "其真实入口，禁止为绕过错误偷偷换成通用 RLC/S 参数器件。"
    ),
    "evidence": (
        "【结果证据】进程退出成功不等于仿真验证通过；必须确认本次 status、日志、"
        "新生成的 .ds，并实际读取目标频段、频点数、曲线与有限数值，保存网表/日志/"
        "数据集路径。缺模型、缺映射、无数据集、取消/超时或部分结果不能报完整成功。"
        "仿真链路恢复与电路指标达标分别判断；ADS 仿真数据不得称为硬件实测。"
        "依赖指纹 incomplete 需如实保留，并与仿真加载失败区分，不得改写成 complete。"
    ),
    # 优化回路（run_optimization，2026-11-11 契约 §1.5）：结论纪律单列一条。
    # 注意：_SIMULATION_RULE_BINDINGS 的绑定循环在文件中部已经跑完，本波既有行
    # 一律不动 —— 这条规则由下面 run_optimization 工具条目直接拼进 description；
    # 第二波 lead 若要把它绑到别的工具，往 _SIMULATION_RULE_BINDINGS 里补即可。
    "optimization": (
        "【优化结论纪律】优化结论必须由优化作业内新鲜仿真复核；"
        "代理模型预测值不得写入结论；包络外选点必须如实标记。"
    ),
}

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_workspace_info",
            "description": "获取当前 ADS 工作区状态：是否打开、工作区路径、已挂接的库（含可写库）。任何操作前先调用它了解环境。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_workspace",
            "description": (
                "把已存在的工作区挂回当前会话（不创建、不修改磁盘）。ADS 重启后"
                "报\"当前没有打开的工作区\"时的标准恢复手段：path 省略即打开最近"
                "一次使用的工作区。path 可给完整工作区目录、以路径分隔符结尾的"
                "父目录（在其一层子目录里找），或名称/名称片段（在最近记录与已知"
                "根目录里解析）；名称片段命中多个时返回 ambiguous 与 candidates，"
                "必须让用户选择，禁止自行挑一个，禁止全盘扫描或遍历盘符找 lib.defs。"
                "切换到另一个工作区会丢弃当前未保存修改：必须用户确认后才传"
                "force=true；已打开同一工作区不受影响。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "完整工作区目录 / 以分隔符结尾的父目录 / 名称或名称片段；省略用最近一次使用的工作区",
                    },
                    "force": {
                        "type": "boolean",
                        "description": "切换到另一个工作区时是否强制（会丢弃当前未保存修改），默认 false；必须用户确认后才传 true",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_workspaces",
            "description": (
                "发现已有工作区（只读：不创建、不打开）。用户说了工作区名字但没给"
                "完整路径时**优先调用本工具**按名称/路径片段查找；禁止全盘扫描、"
                "禁止遍历盘符、禁止用 run_python 猜路径。返回候选的 name/path/"
                "valid/last_used；命中多个时把候选列给用户选择，不要自行挑一个。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "按名称/路径片段过滤，大小写不敏感；省略则返回最近使用与已发现的工作区",
                    },
                    "max": {
                        "type": "integer",
                        "description": "最多返回条数，默认 20，上限 100",
                    },
                    "roots": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "额外的扫描根目录，通常省略（ADS 端按已知根目录与最近记录解析）",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_workspace",
            "description": (
                "在磁盘上新建一个 ADS 工作区，默认创建后立即打开（open=true）。"
                "name 与 path 至少给一个，都给时以 path 为准。目标目录已存在时"
                "拒绝创建（reason=exists）且绝不覆盖/删除任何内容。当前已有其它"
                "工作区打开时，切换会丢弃其未保存修改，必须用户确认后才传"
                "force=true（否则返回 needs_force）。建目录请用本工具，不要用"
                "run_python 手工 os.makedirs。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "工作区名（即目录名），非法字符会被拒绝",
                    },
                    "root": {
                        "type": "string",
                        "description": "父目录；省略时按默认工作区根目录解析",
                    },
                    "path": {
                        "type": "string",
                        "description": "完整目标路径；与 name 至少给一个，都给时以 path 为准",
                    },
                    "library": {
                        "type": "string",
                        "description": "创建后新建的首个可写库名，省略则不建库",
                    },
                    "open": {
                        "type": "boolean",
                        "description": "创建后是否立即打开，默认 true",
                    },
                    "force": {
                        "type": "boolean",
                        "description": "当前已有其它工作区打开时是否强制切换（会丢弃未保存修改），默认 false；必须用户确认后才传 true",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_designs",
            "description": "列出可写库中的设计（cell）及其视图（schematic/layout/symbol 等）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "max_cells": {"type": "integer", "description": "每个库最多返回的 cell 数，默认 50"}
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_design_variables",
            "description": "读取某个设计中 VAR 变量方程的当前值（按 VAR 实例分组）。修改前必须先读取。",
            "parameters": {
                "type": "object",
                "properties": {
                    "library": {"type": "string", "description": "库名"},
                    "cell": {"type": "string", "description": "设计（cell）名"},
                    "view": {"type": "string", "description": "视图名，默认 schematic"},
                },
                "required": ["library", "cell"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_design_variables",
            "description": "修改设计中 VAR 变量的值并保存。values 是 {变量名: 表达式或数值} 字典，值可以是带单位的 ADS 表达式（如 \"2.5 kOhm\"）。默认写到第一个 VAR 实例，可用 instance 指定。",
            "parameters": {
                "type": "object",
                "properties": {
                    "library": {"type": "string"},
                    "cell": {"type": "string"},
                    "view": {"type": "string", "description": "默认 schematic"},
                    "values": {
                        "type": "object",
                        "description": '{变量名: 值}，如 {"Rbias": "120 Ohm"}',
                    },
                    "instance": {"type": "string", "description": "目标 VAR 实例名，默认第一个"},
                },
                "required": ["library", "cell", "values"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "build_schematic",
            "description": (
                "【建图首选】一次性完成：放元件 + 设参数 + 连线 + 保存 + 只读复核 + "
                "连通核对 + 导线几何复核。保存前失败不会写入；保存后复核失败会报错并提供备份，"
                "设计可能已落盘。失败后不要在该设计上继续追加修改。"
                "\n推荐 layout=\"auto\"（instances 全部不写坐标时缺省即 auto）："
                "工具按信号流自动布局并做紧凑化——端口链一行从左到右，相邻间距按"
                "符号与参数文字实际占用逐对计算（RLC 链 1.4、长参数器件留避让通道）；"
                "分支行距按上一行内容动态计算；接地支路就近挂所属节点旁成组"
                "（不独占整行）；共享 GND 按伙伴引脚就近挂置；偏置/供电围绕所服务"
                "器件组织；隔离电阻等竖放桥自动选文字干净且连线不穿字的落位；"
                "威尔金森/分配器类一分二~一分五自动对称；标注避让、GROUND 朝向、"
                "端口朝向全部自动。布局按四象限模板分区（R-36..R-39，信息级）："
                "上左区(x<0,y>0)=INCLUDE/VAR/MSUB/控制器（逐行上移防互压），"
                "上右区(x>0,y>0)=NOTE/TEXT/EQN 文字注释，下区(y≤0)=主电路"
                "（x 从 0 起、最高点 y≤0，与注释区留≥1.0 间隔；原点为分界）。"
                "给任何实例写了坐标则按 explicit "
                "尊重手工位置。电气拓扑不受布局影响。"
                "\nlayout=auto 的硬边界（R-20）：只支持**空设计**或 recreate=true（先备份再清空重建）。设计里已有实例时再调 auto 会直接报错——增量追加必须给每个新实例显式写 x/y。另：auto 会剥掉 mirror、并把共享地拆成 GND_local2/3…，这些是自动结果，不要当成后续调用的输入。"
                "\n端口首选 ads_simulation:TermG：单引脚、自带地参考（网表第二节点即全局地），"
                "不需要接 GND。ads_simulation:Term 只用于确需独立参考端的场合，"
                "且其 1 号脚（地）必须接 GROUND，否则仿真门禁会拦截。"
                "手动布局时每个 instance 需要 master、name、x、y，"
                "可选 angle/mirror/params（参数名->值）；连线 connections 每项 "
                "{\"a\": [实例名, 引脚], \"b\": [实例名, 引脚]}；VAR 用 var 字段。"
                "\n**手动坐标的尺度**：ADS 标准符号宽约 1 个坐标单位，相邻元件间距取 3~8；不要把物理尺寸（如 1000 mil）当坐标单位。尺度门禁 R-19 的判据是「任一连接距离 > 200 × 符号中位长边」即拒写。"
                "\nlayout=auto 的返回体含 netlist_equivalence（磁盘网表与请求连接的"
                "逐引脚等价核对，ok=false 即拓扑被改，R-23）、annotation_issues（保存后"
                "按实测标注框做归属复核：文字距符号>1.2 格=悬空 R-17、文字互压 R-18，按实例"
                "点名；空=全部贴符号）与 geometry.metrics（导线总长/绕行系数/拐弯/"
                "重复段/平行出线，以及紧凑度：主电路与全图 bbox 面积/最长导线段/"
                "超长连接数/接地支路总长——验收紧凑布局直接读这里，不要只看"
                "detour_ratio≈1）。"
                "\n所有导线（含手工 waypoints）逐段强制正交，报错文案以 [R-xx 名称] 开头，"
                "可直接对照 addon/ads_agent/schematic_rules.py 的规则表："
                "R-01 斜段 / R-02 穿符号体 / R-03 经过异网引脚 / R-04 贴边骑行 / "
                "R-05 异网交叉 / R-06 异网共线重叠 / R-07 异网 T 形搭接 —— 阻断；"
                "R-08/R-09/R-10 同网交叉、重叠、T 形分支 —— 仅 warning。"
                "\ncell 不存在会自动创建；recreate=true 表示清空重建（会先强制备份，"
                "备份失败则拒绝执行，R-21）。返回里有 sim_readiness.problems：距「能仿真」还缺什么（R-25 缺控制器 / R-26 基板引用断裂 / R-27 端口自短路 / R-28 端口地脚无参考 / R-29 悬空引脚）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "library": {"type": "string"},
                    "cell": {"type": "string"},
                    "view": {"type": "string", "description": "默认 schematic"},
                    "recreate": {"type": "boolean",
                                  "description": "true = 清空重建（先备份，失败拒绝）；默认 false = 追加"},
                    "layout": {"type": "string",
                               "enum": ["auto", "explicit"],
                               "description": "auto = 按信号流自动布局，四象限模板：上左=INCLUDE/VAR/MSUB/控制器，上右=NOTE/TEXT/EQN，下区=主电路（R-36..R-39）（推荐；instances 全部"
                                              "不写坐标时缺省即 auto）；explicit = 用给定的 x/y"},
                    "allow_large_geometry": {"type": "boolean",
                                             "description": "绕过 R-19 尺度门禁的应急开关：确需超长导线时才设 true。正常布局请改坐标，不要用它掩盖尺度错误"},
                    "instances": {
                        "type": "array",
                        "description": "要放置的实例清单（layout=auto 时 x/y 可省）",
                        "items": {
                            "type": "object",
                            "properties": {
                                "master": {"type": "string", "description": "如 ads_tlines:MLIN、ads_simulation:TermG（推荐端口）、ads_tlines:MSUB"},
                                "name": {"type": "string"},
                                "x": {"type": "number", "description": "手工坐标（layout=explicit 时必填）。ADS 标准符号宽约 1 个坐标单位，相邻间距取 3~8；不要用物理尺寸当坐标（R-19）"},
                                "y": {"type": "number", "description": "同 x"},
                                "angle": {"type": "number", "description": "度；layout=auto 时端口角度自动规范，可省略"},
                                "mirror": {"type": "string"},
                                "params": {"type": "object",
                                           "description": '{参数名: 值}，如 {"Subst": "MSUB1", "W": "W50"}'},
                            },
                            "required": ["master", "name"],
                        },
                    },
                    "var": {
                        "type": "object",
                        "description": "可选：放一个 VAR 变量方程实例",
                        "properties": {
                            "name": {"type": "string", "description": "默认 VAR1"},
                            "x": {"type": "number"},
                            "y": {"type": "number"},
                            "values": {"type": "object",
                                       "description": '{变量名: 表达式}，如 {"Z0": "50 Ohm"}'},
                        },
                        "required": ["values"],
                    },
                    "connections": {
                        "type": "array",
                        "description": "要连的线：两两引脚之间按符号外框避障；端点不共轴时自动走正交线，避免穿元件及线段交叉重叠",
                        "items": {
                            "type": "object",
                            "properties": {
                                "a": {"type": "array", "items": {}, "description": "[实例名, 引脚号或名]"},
                                "b": {"type": "array", "items": {}, "description": "[实例名, 引脚号或名]"},
                                "waypoints": {"type": "array",
                                              "description": "可选：手工指定正交折点 [[x,y],...]；穿符号、交叉或重叠时拒绝建图",
                                              "items": {"type": "array", "items": {"type": "number"}}},
                            },
                            "required": ["a", "b"],
                        },
                    },
                },
                "required": ["library", "cell"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_connections",
            "description": (
                "只读体检一个设计：实例 / 仿真控制器 / 端口 / 网络数 / 悬空引脚 / "
                "基板引用 / 指定连线是否真的连通。problems 列出的是 run_simulation "
                "门禁会拦截的问题（如缺控制器、缺端口、基板引用断裂）；warnings 只是疑点。"
                "修改设计后、仿真前用它确认状态，比直接撞仿真报错省得多轮探索。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "library": {"type": "string"},
                    "cell": {"type": "string"},
                    "view": {"type": "string", "description": "默认 schematic"},
                    "connections": {
                        "type": "array",
                        "description": "可选：要核对的连线，格式同 build_schematic.connections",
                        "items": {
                            "type": "object",
                            "properties": {
                                "a": {"type": "array", "items": {}},
                                "b": {"type": "array", "items": {}},
                            },
                            "required": ["a", "b"],
                        },
                    },
                },
                "required": ["library", "cell"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "audit_rf",
            "description": (
                "射频物理审查（原理图级 + Layout 级）。原理图级：按微带/共面模型核对"
                "基板与导体参数、工作频率、目标阻抗一致性、电长度；MTEE 按旋转后的实际"
                "引脚坐标判定 1/2/3 端并逐端核对 W1/W2/W3 与相接线宽（贯穿对默认 W1=W2，"
                "有意变宽须有过渡结构及理由）；检查 90° 直接相接无弯折元件。"
                "Layout 级：读取真实 Layout 铜皮，检查未切角直角弯折、同层重叠、"
                "间隙、接地层缺失，并与原理图实例名对应；没有 Layout 视图或为空时"
                "如实返回『未完成 Layout 验证』。LineCalc 在本环境不可程序化调用，"
                "闭式核对一律标注验证状态，绝不臆造 W/G/L。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "library": {"type": "string"},
                    "cell": {"type": "string"},
                },
                "required": ["library", "cell"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_simulation",
            "description": "对指定设计生成网表并用 hpeesofsim 仿真，返回数据集路径与全部输出变量名。设计内需已放置仿真控制器（AC/S-param/DC 等）。耗时操作，请耐心等待。",
            "parameters": {
                "type": "object",
                "properties": {
                    "library": {"type": "string"},
                    "cell": {"type": "string"},
                    "view": {"type": "string", "description": "默认 schematic"},
                },
                "required": ["library", "cell"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_dataset",
            "description": (
                "读取 .ds 数据集中指定表达式的数值：返回统计量（最小/最大/首/末）与样例行，"
                "并导出 CSV。数值结论必须来自本工具，不得臆造。"
                "数据集顶层是**数据块**（如 S 参数控制器块 SP1.SP），块内列才是 S[1,1]；"
                "表达式写成 \"块名\"（读整块）或 \"块名.列名\" 都行，"
                "先不带 expressions 调一次可列出真实块名。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": ".ds 数据集路径（run_simulation 会返回）"},
                    "expressions": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "要读取的表达式，如 [\"SP1.SP\"] 或 [\"SP1.SP.S(1,1)\"]"
                            "（S[1,1] 与 S(1,1) 等价）；留空则列出全部块名"
                        ),
                    },
                    "max_rows": {"type": "integer", "description": "返回的样例行数，默认 5"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_python",
            "description": (
                "在 ADS 进程内执行 Python 代码（可调用 keysight.ads.de 全部 API），返回 stdout。"
                "代码会展示给用户，请写清晰、带 print 输出。"
                "【重要】执行环境在多次调用之间是保持的：变量、import、已查到的对象都会留着，"
                "不要重复 import 或重复查找同一个对象。已为你预置：de（keysight.ads.de）、"
                "db_uu、os、json、inspect，以及辅助函数——ws() 取当前工作区、"
                "ls(obj) 列出成员（不传参则给出工作区与可用库的速览）、"
                "sig(obj, '方法名') 直接打印方法签名；建图/改图相关："
                "odesign(lib, cell, write=True)（自动先备份）、recreate、put、wire、connect、"
                "setp、params、save、save_verify(lib, cell)（保存后只读复核+导线几何复核）、"
                "backup(lib, cell)、audit(lib, cell)、pins、mkcell、cells、libs。"
                "【导线硬门禁】wire() 斜段/穿符号/与已有导线交叉重叠直接报错；"
                "connect() 自动走正交并避障（找不到合格路径报错，绝不画斜线）；"
                "save() 保存前跑几何检查，斜线/异网交叉在落盘前拦截。"
                "直接调 design.add_wire 会绕过门禁 —— 禁止，一律用 wire/connect。"
                "【建图/改图一律优先用 build_schematic 工具】只有它覆盖不到的操作才用本工具，"
                "且保存后必须 close 写句柄并调用 save_verify 复核。"
                "探索不熟悉的 API 时，务必用 ls/sig 一次看清（例如 "
                "print(sig(cell, 'create_view'))），并把多个问题合并到这一次调用里一起 print。"
                "【禁区·会被慢速检测】本工具在 ADS 主线程同步执行，**无法中途中断**："
                "数值优化（scipy.optimize.minimize 等）、曲线拟合、大规模参数扫描/搜索、"
                "大文件数据处理一律用 run_compute（独立计算进程，可取消、可超时回收），"
                "否则界面会冻结到脚本跑完为止。本工具只用于 ADS 对象读写这类短操作。"
            ),
            "parameters": {
                "type": "object",
                "properties": {"code": {"type": "string", "description": "完整 Python 代码"}},
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_traces",
            "description": (
                "读取 .ds 数据集里的**完整曲线**（x/y 数组 + 单位 + 数据来源），"
                "用于画曲线和带内指标判定。read_dataset 只给统计量摘要；"
                "要判断「带内增益是否 ≥15 dB」这类问题必须用本工具拿到完整数据。"
                "返回的数值即实测值，禁止改写。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": ".ds 数据集路径"},
                    "expressions": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "要读的表达式，如 [\"dB(S(2,1))\", \"dB(S(1,1))\"]",
                    },
                    "max_points": {
                        "type": "integer",
                        "description": "单条曲线的点数上限（默认 50000，超出则保极值降采样并标 truncated）",
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_schematic",
            "description": (
                "在 ADS 中打开指定的原理图（library / cell / view）。"
                "用户说「打开看看 / 打开原理图」时调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "library": {"type": "string"},
                    "cell": {"type": "string"},
                    "view": {"type": "string", "description": "默认 schematic"},
                },
                "required": ["library", "cell"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_shared_model_packages",
            "description": (
                "查询 ADS Agent 统一 libraries 目录中已备份的原厂模型 ZIP。"
                "用户提到其它 Workspace 上传的模型、libraries 中的库或跨工程导入时先调用。"
                "返回 package_id、厂家、版本和包类型；选择时使用返回的真实 package_id。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "按文件名、厂家、版本、型号或 package_id 搜索"},
                    "package_kind": {"type": "string", "enum": ["", "touchstone", "design_kit", "mixed", "unknown"]},
                    "max_items": {"type": "integer", "description": "最多返回条数，默认 50"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_shared_models",
            "description": (
                "在统一 libraries 备份的 ZIP 中按具体型号、cell 或库名检索真实文件证据。"
                "无需先解压到工作区。返回所属 package_id 和包内文件证据，"
                "用户明确要求使用时再调用 import_shared_model_package。"
                "检索命中不代表模型已加载或已通过仿真；候选不唯一时先确认型号。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "实际料号、cell 或库名"},
                    "max_items": {"type": "integer", "description": "最多返回条数，默认 50"},
                    "package_kind": {"type": "string", "enum": ["", "touchstone", "design_kit", "mixed", "unknown"]},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "import_shared_model_package",
            "description": (
                "把统一 libraries 目录中备份的模型包复制到当前 ADS Workspace，"
                "然后执行安全解压、索引及只读库挂接。用户明确要求从 libraries 导入/使用时调用。"
                "必须先用 list_shared_model_packages 或 search_shared_models 得到真实 package_id。"
                "目标 Workspace 由系统绑定，不能传路径。导入成功仍需验证模型后才可称可用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "package_id": {"type": "string", "description": "共享库查询返回的 package_id"},
                    "kit_root": {"type": "string", "description": "多候选套件根时从 inspect_model_package 返回值中选"},
                    "vendor_filter": {"type": "string", "description": "可选厂家库过滤"},
                },
                "required": ["package_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_model_packages",
            "description": (
                "列出当前 ADS Workspace 里已保存的**原厂模型压缩包资产**"
                "（用户通过聊天附件上传的 ZIP）。返回每个包的 package_id、原始文件名、"
                "识别出的包类型（touchstone / design_kit / mixed / unknown）、供应商、版本、"
                "处理状态、型号数量。\n"
                "**package_id 是唯一稳定的句柄**（形如 pkg_xxxxxxxxxxxxxxxx），"
                "后续所有模型工具都用它，不要用文件名指代。\n"
                "用户说「我之前上传的村田/TDK 模型」「上次那个包」时先调它。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "package_kind": {
                        "type": "string",
                        "enum": ["", "touchstone", "design_kit", "mixed", "unknown"],
                        "description": "按包类型过滤，留空返回全部",
                    },
                    "state": {
                        "type": "string",
                        "description": "按状态过滤，如 ready / pending_import / failed；留空返回全部",
                    },
                    "max_items": {"type": "integer", "description": "最多返回条数，默认 50"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_model_package",
            "description": (
                "查看某个模型包的详细信息：包结构识别依据（evidence）、套件根目录候选、"
                "内含文件类型统计、型号索引、库挂接信息、验证结果与最近错误。\n"
                "**不解压、不加载、不执行包内任何脚本** —— 只读清单与索引。"
                "用户问「这个包里有什么」「能不能用」时先调它再决定是否导入。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "package_id": {"type": "string", "description": "包 ID，如 pkg_ab12cd34ef567890"},
                    "include_models": {
                        "type": "boolean",
                        "description": "是否返回完整型号索引，默认 true",
                    },
                    "max_models": {"type": "integer", "description": "型号索引返回上限，默认 200"},
                },
                "required": ["package_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "import_model_package",
            "description": (
                "把已保存的模型包**按需**解压并导入当前 ADS Workspace："
                "安全解压 → 识别套件根目录 → 通过官方 API 挂接到本工作区 → 建模型索引。\n"
                "**只有用户明确要求导入/解压/使用某个包时才调用**（如「解压刚才那个包」"
                "「导入之前上传的 TDK 模型」）。上传本身不会自动导入。\n"
                "Design Kit 默认以**只读**方式挂接到目标工作区（不会去改全局 Favorite "
                "Design Kit 设置，也不会给原厂库写权限）。\n"
                "同一个包重复导入是幂等的，不会产生重复挂接。\n"
                "导入完成**不等于**模型可用 —— 必须再用 validate_model_import 验证。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "package_id": {"type": "string", "description": "包 ID"},
                    "kit_root": {
                        "type": "string",
                        "description": "可选：套件根目录的包内相对路径。识别出多个候选时必须先"
                                       "inspect_model_package 看 candidates，再由你或用户选定，"
                                       "不要武断选第一个",
                    },
                    "vendor_filter": {
                        "type": "string",
                        "description": "可选：只导入属于该供应商的库（如 tdk / murata / infineon）",
                    },
                },
                "required": ["package_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_vendor_models",
            "description": (
                "在**已挂接到当前工作区的**原厂模型库里检索可用元件（cell），"
                "包含只读的原厂库 —— 这弥补了 list_designs 只能看到可写库的限制。\n"
                "可按库名、名称前缀、类型（design_kit / builtin / workspace）过滤。\n"
                "返回元件的库:cell 引用、视图列表与元件模型定义（model_def）里真实读到的"
                "参数定义 —— 拿不到参数就如实标 null，**不要根据元件名猜参数默认值**。"
                "\n选型时**必须先调用本工具拿到真实的库名与 cell 名**，"
                "绝不编造库名、cell 名或参数值。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "library": {"type": "string", "description": "限定某个库；留空查所有已挂接库"},
                    "name_prefix": {"type": "string", "description": "cell 名前缀过滤，如 TDK_ / BFP"},
                    "max_items": {"type": "integer", "description": "最多返回条数，默认 100"},
                    "include_params": {
                        "type": "boolean",
                        "description": "是否读取每个元件的 model_def 参数定义，默认 true；"
                                       "元件很多时建议关掉以免响应过大",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_vendor_model_info",
            "description": (
                "查看**单个**元件的详细信息：所属库与库模式（只读/可写）、cell、视图、"
                "model_def 的参数定义（名称/类型/默认值/取值范围/单位）、端口定义、"
                "以及该元件在模型索引里的频率范围与参考阻抗（仅当文件里真实声明时才给值）。\n"
                "用于回答「这个型号有哪些参数可设」「参考阻抗是多少」这类问题。"
                "\n**频率范围覆盖不到目标频段时要明确提示，不静默外推**；"
                "**固定型号的 S 参数模型不能当连续电容/电感值修改** —— "
                "外围连续参数优化与原厂型号离散选型是两件事，不要混为一谈。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "library": {"type": "string"},
                    "cell": {"type": "string"},
                    "view": {"type": "string", "description": "默认 schematic"},
                },
                "required": ["library", "cell"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_model_parts",
            "description": (
                "在已挂接的原厂模型库里**按目标参数反查料号**（选型）。\\n"
                "原厂套件（村田/TDK/…）的元件参数常是「离散选项表」：例如电感 cell 的 "
                "PartNumber 只能从上百个料号里选，**不能自填 18nH** —— 填数值会被拒绝，"
                "派生字段（Value/Tolerance/RatedCurrent/FreqRange）由原厂回调自动填且不进网表。\\n"
                "★ 需要某个值的元件时先用本工具：value='18nH'（可加 tolerance、"
                "rated_current_min、freq_min/freq_max、part_type）→ 拿到真实料号与 form。\\n"
                "把返回的 form（或 part_number）写进对应参数即可，例如 "
                "parameters={'PartNumber': 'LQW18AN18NJ00'}。\\n"
                "结果全部来自真实枚举的 ModelParam.formset 常量 form；没命中就如实说没有，"
                "**绝不按料号编码规则猜型号**。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "library": {"type": "string",
                                "description": "限定某个库；留空扫工作区里的 Design Kit 库"},
                    "include_builtin": {"type": "boolean",
                                        "description": "是否连内置库一起扫，默认 false"},
                    "cell": {"type": "string", "description": "限定单个 cell"},
                    "cells": {"type": "array", "items": {"type": "string"},
                              "description": "限定多个 cell"},
                    "name_prefix": {"type": "string", "description": "cell 名前缀，如 LQW18"},
                    "param": {"type": "string",
                              "description": "限定参数名，如 PartNumber；留空扫所有有选项表的参数"},
                    "part_number": {"type": "string", "description": "料号/形式名子串"},
                    "query": {"type": "string", "description": "在标签文本里搜子串"},
                    "value": {"type": "string",
                              "description": "目标值，如 '18nH' / '100nF' / '0.85mm'"},
                    "value_tolerance": {"type": "string",
                                        "description": "值的容差：'5%' 或 '0.5[nH]'，默认几乎相等"},
                    "tolerance": {"type": "string",
                                  "description": "容差条件：子串或量，如 '+/-0.5[nH]'"},
                    "part_type": {"type": "string",
                                  "description": "Type 子串，如 'Wound' / 'X7R'"},
                    "rated_current_min": {"type": "string",
                                          "description": "额定电流下限，如 '700mA'"},
                    "freq_min": {"type": "string", "description": "工作频段下限，如 '50MHz'"},
                    "freq_max": {"type": "string", "description": "工作频段上限，如 '6GHz'"},
                    "max_results": {"type": "integer", "description": "返回上限，默认 20"},
                    "budget_s": {"type": "number", "description": "扫描时间上限秒，默认 30"},
                    "refresh": {"type": "boolean", "description": "清空选项表缓存后重扫"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "repair_model_includes",
            "description": (
                "补齐设计里缺失或为空的**模型 Include**，并用网表证明它真的生效。\\n"
                "为什么需要：原厂套件（村田等）的模型必须靠 `#include` 指向包内 "
                "circuit/models 下的 .net（例如 encode.net）才能被仿真器识别。设计里只放一个 "
                "NetlistInclude 元件、但 IncludeFiles 还是空的占位 `[['', '']]` 时，网表里"
                "一条 #include 都没有 —— 静态校验全绿，仿真却报 undefined model / "
                "coded model 加载失败。\\n"
                "本工具会：① 读该设计用到的已挂接库，找出 circuit/models 下真实 .net；"
                "② 把空的 NetlistInclude 就地填成这些文件（SDK 不能删除实例，只能就地修），"
                "或补原厂 `<lib>_Include` 元件；③ 保存后重开只读生成网表，逐个核对文件"
                "确实被 #include，返回 include 列表与缺失项。\\n"
                "**这只证明「可以进入仿真」，不等于仿真已通过** —— 出结果还要 run_simulation。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "library": {"type": "string", "description": "设计所在库，如 DAB_ATX_lib"},
                    "cell": {"type": "string", "description": "设计名，如 MURATA_SMOKE"},
                    "view": {"type": "string", "description": "视图，默认 schematic"},
                    "dry_run": {"type": "boolean",
                                "description": "只报告会补哪些文件，不写设计；默认 false"},
                },
                "required": ["library", "cell"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "validate_model_import",
            "description": (
                "验证某个元件模型在当前工作区里**真的可用**：库是否已挂接、"
                "cell 是否存在且可解析、请求参数是否与元件定义一致、"
                "端口定义与数量、以及当前工作区与模型包所属工作区是否一致。\n"
                "**模型与文件指纹的分阶段证据会写入工作区台账**；单个元件验证不代表整包"
                "可用，整包只有在完整索引中的每个模型都达到仿真验证后才会标记就绪。\n"
                "run_smoke_sim=true 时会额外做一次最小基础仿真（建临时 cell、放元件、"
                "跑仿真）来实证；默认 false，**用户没要求验证就不要自动跑耗时仿真**。"
                "\n型号切换时用它核对端口定义、参数与连接方式是否匹配。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "library": {"type": "string"},
                    "cell": {"type": "string"},
                    "master": {"type": "string"},
                    "model_file": {"type": "string", "description": "Touchstone 文件路径；可为当前工作区相对路径"},
                    "package_id": {"type": "string"},
                    "model_id": {"type": "string"},
                    "component": {"type": "string"},
                    "variant": {"type": "object"},
                    "parameters": {
                        "type": "object",
                        "description": "要放置的元件参数，如 {\"Freq\": \"2.4 GHz\"}；留空只做静态校验",
                    },
                    "run_smoke_sim": {
                        "type": "boolean",
                        "description": "是否额外做一次最小基础仿真实证，默认 false",
                    },
                    "require_smoke_sim": {"type": "boolean"},
                    "target_band": {"type": "object"},
                    "bias": {"type": "object"},
                    "package": {"type": "string"},
                    "temperature": {"type": "string"},
                },
                "anyOf": [
                    {"required": ["library", "cell"]},
                    {"required": ["model_file"]},
                    {"required": ["master"]},
                ],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_vendor_palette",
            "description": (
                "把**已导入并挂接**的原厂元件包在 ADS **原生元件列表**里打开/定位："
                "让用户在 ADS 真正自带的 Palette / Component Library 里看到该包的真实"
                "分类与元件，再点击放置并选真实料号。\n"
                "**仅当用户明确要求在原生元件列表中打开时调用**"
                "（如「在 ADS 元件列表里打开它」「把 TDK 分类调出来」）。"
                "只是查看包内容请用 inspect_model_package，不要用本工具。\n"
                "本工具只接受 package_id（及可选的 library / category / view），"
                "**不接受任何文件路径** —— 目标工作区与套件根目录一律由后端从可信"
                "上下文解析，你不要也不要尝试传路径。\n"
                "返回体里的 **limits 要如实转述**：本机 ADS 可能没有程序化打开 Palette "
                "窗口的 API，此时 outcome 会是 loaded_only（库已加载但界面无法代开），"
                "**不得改口说「已为你选中分类」**。打开原生列表也**不代表模型可用** —— "
                "仍需 validate_model_import 验证后才能放进电路仿真。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "package_id": {
                        "type": "string",
                        "description": "包 ID（list_model_packages 返回的稳定句柄）",
                    },
                    "library": {
                        "type": "string",
                        "description": "可选：要定位的库名；留空取该包第一个已挂接库",
                    },
                    "category": {
                        "type": "string",
                        "description": "可选：期望定位的 palette 分类/组名",
                    },
                    "view": {
                        "type": "string",
                        "enum": ["schematic", "layout"],
                        "description": "可选：目标视图，默认 schematic",
                    },
                },
                "required": ["package_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_model_library",
            "description": (
                "统一模型库检索：同时查 器件模型（从 PDF 资料建模发布，含验证结论"
                "与能力边界）和 原厂模型 ZIP 包 的静态型号目录。"
                "用户说「找一下之前保存的某型号」「库里有没有支持这个频段的模型」"
                "「查看这个器件有哪些版本」时调用。\n"
                "返回体区分 source：pdf_modeled（用 import_device_revision 导入）/ "
                "vendor_package（用 import_model_package 导入）。"
                "band_start_hz/band_stop_hz 只命中**已验证频段覆盖**的模型 —— "
                "检索不会为了凑数静默外推。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string",
                              "description": "型号/厂商/别名关键词，如 BFR106"},
                    "part": {"type": "string", "description": "精确型号（归一化匹配）"},
                    "vendor": {"type": "string"},
                    "device_kind": {"type": "string",
                                    "enum": ["jfet", "mosfet", "bjt", "passive_equivalent", "unknown"]},
                    "model_kind": {"type": "string"},
                    "configuration": {"type": "string",
                                      "description": "如 common_source / common_gate"},
                    "status": {"type": "string", "enum": ["candidate", "published"]},
                    "verdict": {"type": "string",
                                "description": "如 validated / validation_incomplete"},
                    "capability": {"type": "string",
                                   "description": "要求支持的能力名；模型明确不支持该能力时不命中"},
                    "band_start_hz": {"type": "number"},
                    "band_stop_hz": {"type": "number",
                                     "description": "与 band_start_hz 一起：只返回已验证频段覆盖该区间的模型"},
                    "max_items": {"type": "integer"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_model_revision",
            "description": (
                "查看器件模型库中指定修订的完整清单：端口映射（引脚角色表）、"
                "能力边界（支持/明确不支持的分析）、偏置与频段条件、验证报告"
                "（分项子结果）、证据引用与依赖指纹。"
                "用户问「这个模型的引脚怎么对应」「它支持什么仿真」「验证报告是什么」时调用。"
                "device_id + model_id 或 revision_id 二选一。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string"},
                    "model_id": {"type": "string"},
                    "revision_id": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "publish_device_model",
            "description": (
                "把已完成建模/验证的模型记录发布到独立器件模型库（原子发布、"
                "内容指纹去重、不可变版本）。发布策略：verdict=validated 才能"
                "成为 published；未达验证通过时必须显式 allow_unverified=true，"
                "以 candidate 状态发布并明确标注 —— 不得把候选模型说成已验证。\n"
                "发布产物：可放置元件（子电路 + 端口映射）+ 依赖 + 验证报告 + "
                "来源证据引用，全部带指纹。同内容重复发布会自动复用既有版本。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "model_id": {"type": "string",
                                 "description": "device_models 的模型记录 ID"},
                    "vendor": {"type": "string",
                               "description": "厂商名（建模任务未带时必填）"},
                    "part_number": {"type": "string",
                                    "description": "型号（默认取建模记录里的型号）"},
                    "display_name": {"type": "string",
                                     "description": "用户指定的显示名/别名"},
                    "aliases": {"type": "array", "items": {"type": "string"}},
                    "physical_package": {"type": "object",
                                         "description": "物理封装信息（须有资料依据）"},
                    "cell": {"type": "string",
                             "description": "元件技术名（默认由型号派生合法名）"},
                    "allow_unverified": {"type": "boolean",
                                         "description": "true=以 candidate 状态发布未验证模型"},
                },
                "required": ["model_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "import_device_revision",
            "description": (
                "把器件模型库中的指定修订导入**当前工作区**：复制依赖文件、"
                "建立可放置的元件 cell（子电路）。幂等 —— 同一修订重复导入直接"
                "复用，不重复建 cell。返回实际 cell 名（原名被占用时会自动换名"
                "并登记，绝不覆盖已有 cell）。\n"
                "用 search_model_library 拿到 device_id/model_id/revision_id 后调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string"},
                    "model_id": {"type": "string"},
                    "revision_id": {"type": "string",
                                    "description": "不传则自动选 published 优先的最新修订"},
                    "library": {"type": "string",
                                "description": "目标可写库；留空取工作区第一个可写库"},
                    "cell": {"type": "string", "description": "元件 cell 名（默认按型号派生）"},
                    "force_rebuild": {"type": "boolean"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "place_device_component",
            "description": (
                "把已导入的器件模型元件放进当前工作区的一张使用电路"
                "（TermG 端口 + 被测元件 + S 参数控制器）。频段自动取模型"
                "**已验证频段**；没有验证结论时退回曲线频段并在返回体标注未验证 —— "
                "不得宣称未验证频段达标。\n"
                "未导入时会自动先导入。放置工具**只建图不直接仿真**；"
                "如需仿真，之后必须调用标准 run_simulation 工具（该路径会记录可信"
                "simulation_id 与数据集指纹），不得从其它后端路径直接启动仿真。"
                "用户说「把某型号放到原理图里」时调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string"},
                    "model_id": {"type": "string"},
                    "revision_id": {"type": "string"},
                    "cell": {"type": "string", "description": "使用电路 cell 名"},
                    "band_hz": {"type": "array", "items": {"type": "number"},
                                "description": "显式频段 [start_hz, stop_hz]；默认用已验证频段"},
                    "library": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "publish_design_result",
            "description": (
                "把一次设计评估发布成对话里的「设计结果页」。后端会用真实 .ds 数据"
                "算出每项指标的实测值与达标结论，并把结果页存进当前项目（重启后可重新打开）。"
                "\n\n【重要】你只提供**设计与指标定义**：要评估哪个设计、看哪些表达式、"
                "判据和目标值是什么。**绝对不要自己填写实测数值或达标结论** —— "
                "那些由确定性评估器从真实数据算出；你填了也会被忽略，并可能被判为编造。"
                "\n\n返回结果里带每项指标的 actual / pass，你必须原样引用，不得与之矛盾。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "requirement": {"type": "string", "description": "用户原始要求原文"},
                    "title": {"type": "string", "description": "结果页标题，留空自动生成"},
                    "design": {
                        "type": "object",
                        "description": "设计引用",
                        "properties": {
                            "library": {"type": "string"},
                            "cell": {"type": "string"},
                            "view": {"type": "string", "description": "默认 schematic"},
                            "workspace": {"type": "string"},
                        },
                        "required": ["library", "cell"],
                    },
                    "band": {
                        "type": "object",
                        "description": "评估频段（带内指标必须给）",
                        "properties": {
                            "start": {"type": "number"},
                            "stop": {"type": "number"},
                            "unit": {"type": "string", "description": "Hz / kHz / MHz / GHz，默认 GHz 建议显式写"},
                        },
                        "required": ["start", "stop", "unit"],
                    },
                    "metrics": {
                        "type": "array",
                        "description": "指标定义列表（每项的目标值与判据由用户要求决定）",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "label": {"type": "string", "description": "中文名，如「带内增益」"},
                                "kind": {
                                    "type": "string",
                                    "enum": ["min_in_band", "max_in_band", "mean_in_band",
                                             "flatness_in_band", "bandwidth_above", "value_at"],
                                    "description": "判据类型：带内最小/最大/均值/起伏/连续带宽/指定频点",
                                },
                                "expr": {"type": "string", "description": "数据集表达式，如 dB(S(2,1))"},
                                "target": {"type": "number", "description": "目标值；bandwidth_above 时是**要求的带宽**（如 0.15，单位 GHz）"},
                                "comparator": {"type": "string", "description": ">= / <= / > / <，留空按 kind 取默认"},
                                "unit": {"type": "string", "description": "目标/实测的单位，如 dB；bandwidth_above 时给带宽单位（GHz）"},
                                "at_hz": {"type": "number", "description": "kind=value_at 时的目标频点（Hz）"},
                                "threshold": {"type": "number", "description": "kind=bandwidth_above 时的纵轴门限（如 15 表示增益 ≥15 dB）"},
                            },
                            "required": ["kind", "expr"],
                        },
                    },
                    "traces": {
                        "type": "array",
                        "description": "要画到结果页上的曲线（留空则按 metrics 里用到的表达式自动去重）",
                        "items": {
                            "type": "object",
                            "properties": {
                                "expr": {"type": "string"},
                                "label": {"type": "string"},
                                "unit": {"type": "string"},
                            },
                            "required": ["expr"],
                        },
                    },
                    "simulate": {
                        "type": "boolean",
                        "description": "是否先跑仿真（默认 true）。false 表示复用已有数据集",
                    },
                    "reuse_dataset": {
                        "type": "boolean",
                        "description": "true = 不重新仿真，直接读 dataset_path 重算指标",
                    },
                    "dataset_path": {"type": "string", "description": "复用数据集时的 .ds 路径"},
                },
                "required": ["design", "metrics"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_design_optimization",
            "description": (
                "仅在用户明确要求优化时，对已有设计任务执行有界的真实仿真优化。"
                "每个候选都实际应用、重新仿真并由评估器判定；自动限制轮数并保存证据。"
                "连续参数优化只允许给变量值；型号离散选型必须提供真实元件替换信息，"
                "若当前没有可安全替换的工作流，应先说明无法自动替换，不要假装已优化。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "job_id": {"type": "string", "description": "已有设计结果页返回的 job_id"},
                    "kind": {"type": "string", "enum": ["continuous", "discrete"]},
                    "candidates": {"type": "array", "items": {"type": "object"}},
                    "max_iterations": {"type": "integer", "minimum": 1, "maximum": 12},
                    "stop_on_first_pass": {"type": "boolean"},
                    "on_error": {"type": "string", "enum": ["stop", "continue"]},
                    "model_conditions": {"type": "object"},
                    "reference_ohm": {"type": "number"},
                    "snap_standard_values": {
                        "type": "boolean",
                        "description": (
                            "连续参数优化（kind=continuous）开启后：每个候选的变量值在"
                            "写入 ADS 前吸附到最近的 E 系列常用值再仿真，仿真出来的"
                            "指标才对应可采购的值。只吸附电阻/电容/电感类单位"
                            "（Ohm/F/H 及 SI 前缀，如 nH/pF/kOhm）；长度、频率、"
                            "无量纲等变量一律不动。默认 false（不吸附）。每轮的"
                            "吸附明细（raw→std、pct_err、未吸附项）记在 "
                            "optimization.iterations[].snap"
                        ),
                    },
                    "snap_tolerance_pct": {
                        "type": "number",
                        "description": (
                            "吸附所用 E 系列由容差（%）决定（IEC 60063，同 rfcalc 的 "
                            "standard_value）：0.1→E192、1→E96、5→E24、10→E12、"
                            "20→E6；取中间值时落到不大于它的那一档（如 7→E24、"
                            "15→E12）。只写 0.1/1/5/10/20 之一即可。默认 5（E24，"
                            "值最密）；想要更常见更便宜的系列给 10（E12）"
                        ),
                    },
                },
                "required": ["job_id", "kind", "candidates", "max_iterations"],
            },
        },
    },
]

# Keep every applicable entry point aligned with the system-level rules.
_SIMULATION_RULE_BINDINGS = {
    "dependencies": {
        "build_schematic", "check_connections", "audit_rf", "run_simulation", "run_python",
        "import_shared_model_package", "inspect_model_package", "import_model_package",
        "list_vendor_models", "get_vendor_model_info", "validate_model_import",
        "open_vendor_palette", "import_device_revision", "place_device_component",
        "search_model_parts", "repair_model_includes",
        "run_design_optimization",
    },
    "environment": {"run_simulation", "run_python", "validate_model_import", "run_design_optimization"},
    "api": {"build_schematic", "run_python", "get_vendor_model_info", "place_device_component"},
    "evidence": {
        "run_simulation", "read_dataset", "read_traces", "validate_model_import",
        "publish_device_model", "publish_design_result", "run_design_optimization",
    },
}
for _tool in TOOLS:
    _function = _tool["function"]
    for _rule, _names in _SIMULATION_RULE_BINDINGS.items():
        if _function["name"] in _names:
            _function["description"] += "\n" + SIMULATION_CALL_RULES[_rule]

# 工具名 -> 派发到 ADS 端的等待秒数（run_simulation 用 config.ini 的 sim_timeout）
TIMEOUTS = {
    "get_workspace_info": 60,
    # 大工作区挂载要读库清单，按 list_designs 同档给
    "open_workspace": 120,
    # 发现只在已知根目录的 1–2 层子目录里扫（ADS 端整体预算 3s），
    # 120 秒足够覆盖网络盘/杀软抖动，又不会让模型干等太久
    "list_workspaces": 120,
    # 建目录 + 建首个库 + 打开：首次挂载大工作区偏慢，按最坏情况给
    "create_workspace": 180,
    "list_designs": 120,
    "get_design_variables": 120,
    "set_design_variables": 180,
    # 一次建图包含 放置+连线+保存+只读复核+连通核对，给足时间
    "build_schematic": 300,
    "check_connections": 120,
    # 物理审查要读原理图全部实例参数 + Layout 全部图形，宽面板设计也不慢
    "audit_rf": 180,
    "read_dataset": 120,
    # 完整曲线可能上万点，序列化 + 传输比摘要慢，给宽一点
    "read_traces": 300,
    "open_schematic": 60,
    "run_python": 600,
    # 只读：打开设计 + 生成网表算指纹（结果复用的版本验证用），不给模型直接调用
    "design_fingerprint": 120,
    # ---- 原厂模型包 ----
    # 模型包工具的等待上限要按"最坏情况"给：解压 40MB 级 Design Kit + 建索引
    # 是几十秒级，挂接要进 ADS 工作区；只读库浏览在大套件里上万个 cell 也偏慢。
    "list_model_packages": 60,
    "inspect_model_package": 120,
    # 挂接要进 ADS 工作区改 lib.defs。编排层按阶段拆开派发（而不是一个大
    # import_model_package），这样取消能在阶段边界生效 —— 对应 ADS 侧
    # model_ops.attach_design_kit。这三个名字漏登记过一次，后端会把它们判成
    # "未知工具"，表现为 Design Kit 挂接 100% 失败且报错误导。
    "attach_design_kit": 900,
    "detach_design_kit": 180,
    "list_readonly_libraries": 120,
    "list_library_components": 300,
    "inspect_component_model": 180,
    # 解压 + 挂接 + 建索引合并在一次调用里，给足预算（120s 在 40MB 包上会超时）
    "import_model_package": 900,
    "import_shared_model_package": 900,
    "list_shared_model_packages": 60,
    "search_shared_models": 120,
    # 上万个 cell 的原厂库：翻库本身不慢，但读取 model_def 参数定义很贵
    "list_vendor_models": 300,
    "get_vendor_model_info": 180,
    # 按目标参数扫全库选项表：formset 枚举是进程内缓存的，但要遍历所有 cell
    "search_model_parts": 240,
    # 就地补 Include 要开设计写句柄 + 保存 + 重开只读生成网表核对
    "repair_model_includes": 180,
    "validate_model_import": 300,
    # 打开/定位原生元件列表：ADS 端要读 eesof_lib_cfg → boot.ael → palette.ael，
    # 首批加载大套件可能触发 aelcomp 重编，给足预算（>240）。
    "open_vendor_palette": 240,
    # 从子电路原理图生成/复核 symbol 视图（读端子 → 生成 → 只读读回）
    "create_component_symbol": 240,
}

# 这些工具**不**派发到 ADS 端，由后端自己处理（见 agent.py）。
# 放进 TOOLS 是为了让模型能调用；放进这里是为了让 tools.call() 明确拒绝，
# 避免误当成 ADS 工具发出去变成一句莫名其妙的"未知工具"。
TOOLS.extend(datasheet_models.TOOL_SCHEMAS)
TOOLS.extend(datasheet_curves.TOOL_SCHEMAS)
TOOLS.extend(device_models.TOOL_SCHEMAS)
# ---------------------------------------------------------------------------
# rftools 计算器 + RF 链路注释 + draw.io（2026-11-05）：三个后端本地工具。
# rftools 走 mcp_bridge（rftools-mcp 子进程，纯离线）；annotate_rf_chain
# 内部驱动 build_schematic 把链路图画进第二象限；open_in_drawio 默认被配置
# 关闭（图内容会发到 diagrams.net）。
# ---------------------------------------------------------------------------
TOOLS.append({
    "type": "function",
    "function": {
        "name": "list_rf_calculators",
        "description": (
            "列出 rftools 离线计算器（197 个，纯本地计算不出网）。可按类别"
            "过滤：rf, pcb, power, signal, antenna, general, motor, protocol, "
            "emc, thermal, sensor, unit-conversion, audio。返回 slug 列表，"
            "用 rf_quick_calc 执行。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "category": {"type": "string",
                             "description": "类别过滤，省略则返回全部（很长，"
                                            "按需过滤）"},
            },
        },
    },
})
TOOLS.append({
    "type": "function",
    "function": {
        "name": "rf_quick_calc",
        "description": (
            "运行 rftools 离线计算器。**传输线综合/分析（微带/带状/同轴/CPW）"
            "优先用本地 rfcalc 系列工具**，本工具用于其余估算：rf-link-budget、"
            "eirp-calculator、radar-range-equation、intermodulation-distortion、"
            "phase-noise-to-jitter、noise-figure-cascade、shielding-"
            "effectiveness、buck/boost-converter、ldo-thermal 等。先不确定"
            "输入名时用 rf_calc_info 查参数 schema。inputs 全是数值。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "slug": {"type": "string",
                         "description": "计算器名（list_rf_calculators 返回的 "
                                        "slug，如 microstrip-impedance）"},
                "inputs": {"type": "object",
                           "description": "{输入名: 数值} 字典，如 "
                                          '{"freq": 2.4e9, "eirp": 30}',
                           "additionalProperties": {"type": "number"}},
            },
            "required": ["slug", "inputs"],
        },
    },
})
TOOLS.append({
    "type": "function",
    "function": {
        "name": "rf_calc_info",
        "description": (
            "查询某个 rftools 计算器需要哪些输入名与输出项（先查再算，"
            "避免 rf_quick_calc 盲试输入名）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "计算器 slug"},
            },
            "required": ["slug"],
        },
    },
})
TOOLS.append({
    "type": "function",
    "function": {
        "name": "annotate_rf_chain",
        "description": (
            "把 RF 链路图（逐级增益/噪声系数）画进当前 ADS 原理图的**第二"
            "象限**（x<0, y>0，四象限模板上左注释区，R-36 口径）。每级一个 "
            "NOTE 注释件（名称 + G/NF + Friis 级联累计值），信号从左往右流向"
            "原点，主电路不受影响（注释件无引脚、不进网表）。内部直接调 "
            "build_schematic 追加写入，复用其备份/复核门禁。blocks 按信号"
            "顺序给 1~12 级。算级联指标也可以先调 rf_quick_calc("
            "noise-figure-cascade) 交叉验证。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "blocks": {
                    "type": "array",
                    "description": "按信号顺序的级清单，每级 "
                                   '{"name": "LNA", "gain_db": 15, "nf_db": 0.8}',
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string",
                                     "description": "级名称（≤24 字符）"},
                            "gain_db": {"type": "number",
                                        "description": "本级增益 dB"},
                            "nf_db": {"type": "number",
                                      "description": "本级噪声系数 dB"},
                        },
                        "required": ["name", "gain_db", "nf_db"],
                    },
                },
                "library": {"type": "string",
                            "description": "目标原理图所在的库"},
                "cell": {"type": "string",
                         "description": "目标设计（cell）名，追加到其原理图"},
            },
            "required": ["blocks", "library", "cell"],
        },
    },
})
TOOLS.append({
    "type": "function",
    "function": {
        "name": "open_in_drawio",
        "description": (
            "在默认浏览器里用 draw.io（app.diagrams.net）打开一张图（传 "
            "mxGraphModel XML / Mermaid / CSV 文本）。**默认关闭**：图内容会"
            "随 URL 发送到 diagrams.net 云端，需用户在 config.ini 的 [agent] "
            "段设 allow_drawio_cloud = true 才可用；返回体错误信息里会带上"
            "开启方法，请如实转告用户，不要绕过。仅适合非机密的示意/分享图。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "content": {"type": "string",
                            "description": "图内容：mxGraphModel XML 或 "
                                           "Mermaid 源码或 CSV"},
                "dark": {"type": "boolean", "description": "深色模式，默认否"},
            },
            "required": ["content"],
        },
    },
})
LOCAL_TOOLS = {"publish_design_result", "run_design_optimization",
               "validate_device_model"} \
    | set(datasheet_models.HANDLERS) | set(datasheet_curves.HANDLERS) \
    | set(device_models.HANDLERS) \
    | {"list_rf_calculators", "rf_quick_calc", "rf_calc_info",
       "annotate_rf_chain", "open_in_drawio"}

# 独立计算工具（2026-10-30）：NumPy/SciPy 优化、拟合、大规模搜索/数据处理
# 在后端的计算子进程里执行，绝不进入 ADS GUI 主线程（run_python 是主线程
# 同步 exec，真实日志里 2976 次 minimize / 78.6 秒的脚本就是这么卡死界面的，
# 长计算与阻塞边界见 README.md）。run_compute 由
# agent._run_compute_tool 经 compute_manager 驱动，不派发到 ADS 端，
# 因此归入 LOCAL_TOOLS。
TOOLS.append({
    "type": "function",
    "function": {
        "name": "run_compute",
        "description": (
            "在独立计算子进程中运行纯数值 Python 代码（NumPy/SciPy 优化、"
            "最小化、拟合、大规模搜索/排序、纯文件数据处理）。代码运行在"
            "独立进程里，不能访问 ADS 设计/工作区/GUI 对象；通过 inputs 显式"
            "传入数据，把最终结果赋给变量 result（或调用 emit_result(obj)）；"
            "长任务应分批运行，每批调用 emit_result 保存当前可用结果，并用 "
            "progress 报进度；在循环和优化器 callback 中检查 should_stop(reserve_s=5)，"
            "为收尾留足时间，或用 time_remaining() 分配剩余时间。预算不足时停止"
            "并提交部分结果；中途超时或崩溃也可恢复最近一次 emit_result。"
            "任何预计超过几秒钟的"
            "计算必须用本工具而不是 run_python——run_python 在 ADS 主线程"
            "同步执行，长计算会把整个界面卡死。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "纯计算 Python 代码；把结果赋给变量 result"
                                   "（可 JSON 序列化的值），或调用 emit_result(obj)",
                },
                "inputs": {
                    "type": "object",
                    "description": "显式输入数据（JSON 值字典），代码里用"
                                   " inputs[\"名字\"] 读取。run_python 的常驻变量"
                                   "不会带进计算进程。代码读取的必填键必须在此传值；"
                                   "只在代码中写 inputs[\"键\"] 不会自动传入数据",
                },
                "timeout_s": {
                    "type": "number",
                    "description": "执行预算秒数（默认 600，上限 7200）；到期后"
                                   "进程被终止并标记 timed_out",
                },
            },
            "required": ["code"],
        },
    },
})
LOCAL_TOOLS = LOCAL_TOOLS | {"run_compute"}
# 后端侧等待上限（秒）：真正的硬预算在计算 worker 内部（timeout_s），
# 这里只是 agent 侧 wait 的兜底，给足排队 + 宽限回收余量。
TIMEOUTS["run_compute"] = 1800

# 数据展示工具（2026-11-05）：把数据集里的真实曲线画成 ADS Data Display
# （.dds 文件）。渲染全程在 ADS 自带 python.exe 的独立子进程里跑（见
# addon/ads_agent/dds_runner.py），后端只拼 DisplaySpec、收结果 JSON，不进
# toolserver、不压 ADS 主线程；由 agent._build_data_display 驱动，所以同
# run_compute 一样归入 LOCAL_TOOLS。
# 契约：docs/specs/数据展示窗口生成接口契约.md §1 / §2 / §12。
TOOLS.append({
    "type": "function",
    "function": {
        "name": "build_data_display",
        "description": (
            "把数据集里的真实曲线画进 ADS 数据展示窗口（Data Display，.dds）："
            "矩形图/堆叠图、Smith 圆图、极坐标图、列表图，一次最多 8 个图。"
            "渲染在 ADS 自带的 python.exe 子进程里完成，不会卡住 ADS 界面。"
            "返回结果 JSON：ok / dds_path / plots / traces / invalid / markers / "
            "degraded；失败时给 error，或 ok=false 配 reason。"
            "用法要点：①先用 read_traces 或 read_dataset 拿到真实的变量名"
            "（如 \"dB(S(2,1))\"、\"Vout\"），不要凭印象编表达式——编错的表达式"
            "不会报错，只会进 invalid；②rect/stacked 只吃实数量，复数量必须用 "
            "dB()/mag()/phase()/real()/imag() 包起来（smith/polar 直接吃复数，"
            "不要再包 dB()）；③skeleton.kind=\"template\" 会复刻 Insert Template "
            "的观感，但模板只提供版式，表达式仍然按 plots 填；④grid 的列数写 "
            "cols（也可写 columns），不写就把所有图排成一行。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "dataset": {
                    "type": "string",
                    "description": "数据集文件（.ds）的绝对路径；直接抄 "
                                   "read_dataset 返回的 path 或 run_simulation "
                                   "给的 dataset_path",
                },
                "plots": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 8,
                    "description": "要画的图，1..8 项，按数组顺序排进显示窗口",
                    "items": {
                        "type": "object",
                        "properties": {
                            "kind": {
                                "type": "string",
                                "enum": ["rect", "stacked", "smith", "polar",
                                         "list"],
                                "description": "rect=矩形图、stacked=堆叠图"
                                               "（这两个只吃实数量）；smith=Smith "
                                               "圆图、polar=极坐标图（吃复数）；"
                                               "list=列表图（纯数值表格）",
                            },
                            "title": {
                                "type": "string",
                                "description": "图标题；不写就用表达式当标题",
                            },
                            "expressions": {
                                "type": "array",
                                "minItems": 1,
                                "items": {"type": "string"},
                                "description": "trace 表达式，变量名必须来自 "
                                               "read_traces（如 \"dB(S(2,1))\"）",
                            },
                            "markers": {
                                "type": "array",
                                "description": "该图上的 marker（可选）",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "name": {
                                            "type": "string",
                                            "description": "marker 名字；不写自动命名",
                                        },
                                        "type": {
                                            "type": "string",
                                            "enum": ["max", "min", "peak",
                                                     "valley", "normal"],
                                            "description": "max/min/peak/valley "
                                                           "自动找极值；normal 是"
                                                           "普通点，配 indep_value 用",
                                        },
                                        "indep_value": {
                                            "type": "string",
                                            "description": "marker 放在哪个自变量"
                                                           "值上（如 \"2.4GHz\"），"
                                                           "normal marker 需要",
                                        },
                                    },
                                },
                            },
                        },
                        "required": ["kind", "expressions"],
                    },
                },
                "skeleton": {
                    "type": "object",
                    "description": "显示窗口版式：blank=空白窗口自动排版；"
                                   "template=套用 Insert Template 模板（默认 blank）",
                    "properties": {
                        "kind": {
                            "type": "string",
                            "enum": ["blank", "template"],
                            "description": "默认 blank",
                        },
                        "template": {
                            "type": "string",
                            "description": "skeleton.kind=\"template\" 时要套的"
                                           "模板名（见 addon/ads_agent/dds_templates.json）",
                        },
                        "trim_extra_plots": {
                            "type": "boolean",
                            "description": "模板图位比 plots 多时，把多余的空图"
                                           "删掉（默认 true）",
                        },
                    },
                },
                "grid": {
                    "type": "object",
                    "description": "图在窗口里的网格排布；不写就按 plots 个数排成一行",
                    "properties": {
                        "rows": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "行数（默认 1）",
                        },
                        "cols": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "列数（默认 = plots 个数）；也可写 columns",
                        },
                    },
                },
                "page": {
                    "type": "string",
                    "description": "窗口里的页名（默认 \"显示\"）",
                },
                "output": {
                    "type": "object",
                    "description": "输出的 dds 文件位置；不写就放到数据集同目录、"
                                   "按数据集名命名",
                    "properties": {
                        "dir": {
                            "type": "string",
                            "description": "输出目录（绝对路径）",
                        },
                        "name": {
                            "type": "string",
                            "description": "文件名（不含 .dds，不能带路径分隔符"
                                           "或冒号）",
                        },
                    },
                },
            },
            "required": ["dataset", "plots"],
        },
    },
})
LOCAL_TOOLS = LOCAL_TOOLS | {"build_data_display"}
# 后端侧等待上限（秒）：真正的硬预算在渲染子进程内部（dds_runner 默认
# 180 秒超时并回收子进程），这里只是 agent 侧兜底的余量。
TIMEOUTS["build_data_display"] = 300

# 原厂模型包工具：由后端读取 Workspace 的模型清单来回答（纯读本地清单，
# 不必把 ADS 叫起来），只有真正要动 ADS 库的导入/验证才派发到 ADS 端。
# 目标 Workspace 一律由**可信应用上下文**（ADS 当前打开的工作区）绑定，
# 绝不接受 LLM 传入的任意路径 —— 否则模型一句"导入到 C:\..."就能写到别处。
MODEL_LOCAL_TOOLS = {
    "list_model_packages",
    "list_shared_model_packages",
    "search_shared_models",
    "inspect_model_package",
    # 器件模型库：检索/详情/发布是本地清单操作；导入/放置要动 ADS 工作区
    "search_model_library",
    "get_model_revision",
    "publish_device_model",
}
DEFAULT_SIM_TIMEOUT = 900
# ADS 端比后端多等一会儿：让"超时"由后端统一报出，而不是 ADS 端先回 504
# 结果后端还在傻等（两边用同一个数值时会出现这种竞态）。
ADS_TIMEOUT_MARGIN = 30


class AdsToolError(RuntimeError):
    pass


class AdsToolTimeout(AdsToolError):
    """执行超时：作业已开跑但没在时限内完成（可能仍在收尾）。"""

    def __init__(self, message: str, job_id: str = ""):
        super().__init__(message)
        self.job_id = job_id


class AdsToolBusy(AdsToolError):
    """ADS 端队列已满：调用方应稍后重试（不是故障，是忙碌）。"""

    def __init__(self, message: str, job_id: str = ""):
        super().__init__(message)
        self.job_id = job_id


def timeout_for(cfg: dict, name: str) -> int:
    """该工具在**后端侧**的等待上限（秒）。"""
    if name == "run_simulation":
        try:
            return max(1, int(cfg.get("sim_timeout") or DEFAULT_SIM_TIMEOUT))
        except (TypeError, ValueError):
            return DEFAULT_SIM_TIMEOUT
    return TIMEOUTS.get(name, 300)


def is_local(name: str) -> bool:
    """是否是后端本地处理的工具（不派发到 ADS 端）。"""
    return name in LOCAL_TOOLS


def is_model_local(name: str) -> bool:
    """是否是模型包的本地只读工具（读清单即可回答，不必叫起 ADS）。"""
    return name in MODEL_LOCAL_TOOLS


def describe_result(name: str, result) -> tuple:
    """把一次工具调用的结果翻译成 (日志级别, 结果标签)。

    过去的坑：HTTP 200 + {"ok": false} 会被记成"成功  run_python_ok=False"，
    排查时极易误读成调用成功。这里把三种结局分开说清：
      失败           —— ADS 端报错（有 error 字段）
      脚本执行失败   —— 请求本身成功，但 run_python 的代码抛了异常（ok=false）
      成功           —— 其余
    """
    if isinstance(result, dict) and "error" in result:
        return "warning", "失败"
    if isinstance(result, dict) and result.get("ok") is False:
        return "warning", "请求成功、脚本执行失败"
    return "info", "成功"


def _default_workspace_root(cfg: dict, name: str, args: dict) -> str:
    """该次调用应由后端补上的默认父目录；不需要补时返回空串。

    ``[agent] workspace_root`` 只服务于 ``create_workspace``：模型既没给
    ``root`` 也没给 ``path`` 时，把它补成 ``root``。ADS 进程拿不到后端配置，
    所以只能在这里注入；其它工具的参数一律不动（空串视同"没给"）。
    """
    if name != "create_workspace" or not isinstance(args, dict):
        return ""
    if args.get("root") or args.get("path"):
        return ""
    return str(cfg.get("workspace_root") or "").strip()


def call(cfg: dict, name: str, args: dict, job_id: str = "") -> dict:
    """Forward a tool call to the ADS-side executor, return its JSON result.

    每次调用生成唯一的 client 侧 job_id（调用方也可传入以便跨面板/后端追踪），
    超时/取消时可用它到 ADS 端 /cancel、/health 查询作业下场 —— 避免"超时后
    不知道作业死活，只能重试一遍"。
    """
    if is_local(name):
        raise AdsToolError(f"{name} 是后端本地工具，应由 agent 处理（不应派发到 ADS）")
    if name not in TIMEOUTS and name != "run_simulation":
        raise AdsToolError(f"未知工具: {name}")
    # [agent] workspace_root：只有 create_workspace 缺 root/path 时补默认父目录。
    # 先复制再改，避免污染调用方传进来的参数字典（agent 可能复用）。
    default_root = _default_workspace_root(cfg, name, args)
    if default_root:
        args = dict(args or {})
        args["root"] = default_root
    # 派发前先确认对端身份：带令牌的请求不能发给"碰巧占了那个端口"的服务
    _verify_toolserver(cfg)
    import uuid
    job_id = job_id or uuid.uuid4().hex
    url = ads_base_url(cfg) + "/execute"
    timeout = timeout_for(cfg, name)
    # 令牌现取（读盘），这样令牌轮换后正在运行的后端也能立刻跟上
    token = ads_auth.ensure_token()
    body = json.dumps(
        {"name": name, "args": args, "timeout": timeout + ADS_TIMEOUT_MARGIN,
         "job_id": job_id}
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            ads_auth.TOKEN_HEADER: token,
        },
        method="POST",
    )
    _t0 = time.perf_counter()

    def _elapsed() -> str:
        return f"{int((time.perf_counter() - _t0) * 1000)}ms"

    log.info("-> %s  参数=%s  超时=%ss", name,
             adslog._clip(adslog.redact(args), 400), timeout)
    try:
        with _LOOPBACK.open(req, timeout=timeout) as resp:
            result = json.loads(resp.read().decode("utf-8"))
        level, label = describe_result(name, result)
        detail = ""
        if isinstance(result, dict) and "error" in result:
            detail = adslog._clip(adslog.redact(result["error"]), 1500)
        elif label != "成功":
            # 脚本失败的原文在这里 —— 排查时最需要的就是这段
            detail = adslog._clip(adslog.redact(str(result.get("stdout", ""))), 1500)
        getattr(log, level)("<- %s  %s(%s)%s", name, label, _elapsed(),
                            f": {detail}" if detail else "")
        return result
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode("utf-8"))
            detail = payload.get("error", "")
        except Exception:
            payload, detail = {}, ""
        if e.code == 503:
            # 队列已满（忙碌）—— 与故障区分开，调用方可稍后重试
            log.warning("<- %s  队列已满(%s): %s", name, _elapsed(), detail)
            raise AdsToolBusy(f"ADS 工具队列已满：{detail or '请稍后重试'}", job_id) from e
        if e.code == 504:
            log.error("<- %s  执行超时(%s) job_id=%s: %s", name, _elapsed(), job_id, detail)
            raise AdsToolTimeout(
                f"工具 {name} 执行超时（>{timeout}s）。作业 job_id={job_id} 可能"
                f"仍在 ADS 端收尾（可在 ADS 端 /health 查询），请勿盲目重复提交。",
                job_id,
            ) from e
        log.error("<- %s  HTTP %s(%s): %s", name, e.code, _elapsed(), detail)
        raise AdsToolError(f"ADS 端返回 HTTP {e.code}: {detail}") from e
    except urllib.error.URLError as e:
        _TOOLSERVER_VERDICT.pop(ads_base_url(cfg), None)
        if isinstance(e.reason, TimeoutError):
            raise AdsToolTimeout(
                f"工具 {name} 通信超时，作业 job_id={job_id} 可能已到达 ADS 且仍在执行；"
                "请先核实作业状态，切勿盲目重复提交。", job_id) from e
        log.error("<- %s  连接失败(%s): %s", name, _elapsed(), e.reason)
        raise AdsToolError(
            f"与 ADS 工具服务通信失败（{url}，job_id={job_id}）。"
            "作业是否已到达 ADS 尚不确定；请先核实状态，切勿盲目重复提交。"
        ) from e
    except TimeoutError as e:
        _TOOLSERVER_VERDICT.pop(ads_base_url(cfg), None)
        # 本端 socket 读超时：连接层面先放弃了，作业可能仍在 ADS 端执行
        log.error("<- %s  执行超时 >%ss job_id=%s", name, timeout, job_id)
        raise AdsToolTimeout(
            f"工具 {name} 执行超时（>{timeout}s）。作业 job_id={job_id} 可能仍在"
            f"ADS 端执行，请勿盲目重复提交。",
            job_id,
        ) from e
    except Exception as e:  # noqa: BLE001 — 任何异常都要留痕
        log.exception("<- %s  未预期异常: %s: %s", name, type(e).__name__, e)
        raise


def cancel_ads_jobs(cfg: dict, job_ids: list) -> dict:
    """请求 ADS 端取消作业（排队中的跳过、执行中的只打标记）。

    返回 {"cancelled": [...], "running": [...], "unknown": [...]}。
    网络失败不抛异常 —— 取消是尽力而为，失败只影响提示精度。
    """
    url = ads_base_url(cfg) + "/cancel"
    body = json.dumps({"job_ids": [str(j) for j in (job_ids or []) if j]}).encode("utf-8")
    req = urllib.request.Request(
        url, data=body,
        headers={"Content-Type": "application/json",
                 ads_auth.TOKEN_HEADER: ads_auth.ensure_token()},
        method="POST",
    )
    try:
        with _LOOPBACK.open(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        log.warning("取消 ADS 作业失败（尽力而为）: %s: %s", type(e).__name__, e)
        return {"cancelled": [], "running": [], "unknown": [],
                "error": f"{type(e).__name__}: {e}"}


# ---------------------------------------------------------------------------
# 设计优化回路（run_optimization，2026-11-11 契约 §1.5/§2/§3）----------------
# 以下全部为纯追加：TOOLS 条目、LOCAL_TOOLS/TIMEOUTS 注册、本地 handler。
# 说明：文件中部的 _SIMULATION_RULE_BINDINGS 绑定循环早已跑完，所以结论纪律
# 规则（SIMULATION_CALL_RULES["optimization"]）在这里直接拼进 description，
# 产出与绑定循环等价；call() 对 LOCAL_TOOLS 成员一律 raise 且属既有行不可动，
# handler 以公开函数形式提供，第二波 lead 在 agent._run_local_tool 里加一个
# 分支调用即完成接线（契约把 handler 的文件归属定为 tools.py）。
# ---------------------------------------------------------------------------

#: 等待工作线程期间同步轮次取消的间隔（秒）。
_OPT_POLL_INTERVAL_S = 0.1
#: 回给模型的 points 尾部条数（完整历史在作业落盘里，不进模型上下文）。
_OPT_POINTS_TAIL = 5
#: 单作业墙钟硬上限（秒）。契约 §1.5：budget.wall_clock_s 上限 14400。
_OPT_WALL_CLOCK_MAX_S = 14400
#: constraints 允许的比较算子（契约 §1.5：v1 仅作可行域过滤）。
_OPT_CONSTRAINT_OPS = (">=", "<=", ">", "<", "==")
#: objectives / constraints 条目允许的指标类型（镜像 design_metrics.KINDS；
#: tests 对拍防漂移）。kind 提示键只接受这些值。
_OPT_METRIC_KINDS = ("min_in_band", "max_in_band", "mean_in_band",
                     "flatness_in_band", "bandwidth_above", "value_at")
#: band 提示键在 {start, stop, unit} 写法下允许的子键。
_OPT_BAND_KEYS_UNIT_FORM = ("start", "stop", "unit")
#: band 提示键在 {start_hz, stop_hz} 写法下允许的子键。
_OPT_BAND_KEYS_HZ_FORM = ("start_hz", "stop_hz")


def _OPT_METRIC_ITEM_PROPERTIES(base: dict) -> dict:
    """objectives / constraints 条目的 JSON Schema 属性（expr + 基础字段 + 提示键）。

    提示键清单与 optimization_job.METRIC_HINT_KEYS（= opt_orchestrator.
    _METRIC_HINT_KEYS）一致：handler 按那份清单校验并透传，这里只是把它
    声明给模型；tests/test_opt_tool_schema.py 对拍防漂移。
    """
    props: dict = {
        "expr": {
            "type": "string",
            "description": "数据集表达式（与 read_traces 同一语法）",
        },
    }
    props.update(base)
    props.update({
        "kind": {
            "type": "string",
            "enum": list(_OPT_METRIC_KINDS),
            "description": (
                "指标口径。不给 kind 时：给了 at/at_hz → value_at；给了 band → "
                "按方向取带内最坏值（maximize→min_in_band，minimize→"
                "max_in_band）；都没有 → mean_in_band + 全扫频范围"
            ),
        },
        "band": {
            "type": ["object", "null"],
            "description": (
                '带内指标的频段：{"start": 2.3, "stop": 2.5, "unit": "GHz"} 或 '
                '{"start_hz": 2.3e9, "stop_hz": 2.5e9}（两种写法不要混用；'
                "start < stop 且均为正）。提交时统一规范成 Hz 存入冻结 spec。"
                "min_in_band/max_in_band/mean_in_band/flatness_in_band/"
                "bandwidth_above 不给 band 时按全扫频范围算"
            ),
        },
        "at": {
            "type": "number",
            "description": "value_at 的目标频点数值，须配 at_unit（如 at=2.4, at_unit=\"GHz\"）",
        },
        "at_hz": {
            "type": "number",
            "description": "value_at 的目标频点（Hz）；给了它就不必再给 at/at_unit",
        },
        "at_unit": {
            "type": "string",
            "description": 'at 的频率单位：Hz / kHz / MHz / GHz / THz',
        },
        "target": {
            "type": "number",
            "description": "（可选）随指标定义记录的目标值，不参与分数；约束请用 op/value",
        },
        "unit": {
            "type": "string",
            "description": (
                "（可选）指标单位，须与曲线纵轴单位同类可比；bandwidth_above 的"
                "取值单位固定为 Hz"
            ),
        },
        "comparator": {
            "type": "string",
            "description": "（可选）随指标定义记录的比较符，不参与分数与可行域判定",
        },
        "threshold": {
            "type": "number",
            "description": "bandwidth_above 的纵轴门限：统计 y>=threshold 的最宽连续带宽（Hz）",
        },
    })
    return props

TOOLS.append({
    "type": "function",
    "function": {
        "name": "run_optimization",
        "description": (
            "提交结构化设计优化作业：在指定 design 上按参数空间自主迭代"
            "「改参→仿真→评估」，每个点带 provenance 记录，结论只引用新鲜仿真。"
            "你（模型）只负责定义 parameter_space / objectives / constraints / 预算，"
            "并在结果返回后解读；不得再用 set_design_variables+run_simulation 手工"
            "循环做 3 个点以上的扫参/寻优（那是本工具的职责）。"
            "\n调用前必须先 get_workspace_info 拿到真实的 workspace/library/cell，"
            "不得编造设计引用；parameter_space 只放真正要扫的连续变量（VAR 名），"
            "带单位的写 unit 字段，数值一律给纯数字。"
            "\n带内指标（增益、驻波、平坦度等）必须在 objectives/constraints 条目里"
            "给 band（如 {\"start\": 2.3, \"stop\": 2.5, \"unit\": \"GHz\"}）：不给 band 的"
            "频段类指标按**全扫频范围**算，带内最优会被带外响应淹没。"
            "\n" + SIMULATION_CALL_RULES["optimization"]
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "workspace": {
                    "type": "string",
                    "description": "工作区（get_workspace_info 返回的当前工作区）",
                },
                "library": {"type": "string", "description": "设计所在库（可写库）"},
                "cell": {"type": "string", "description": "要优化的 cell 名"},
                "view": {"type": "string", "description": "默认 schematic"},
                "parameter_space": {
                    "type": "object",
                    "description": (
                        '{VAR名: {min, max, unit?, log?, step?}}，如 '
                        '{"Rbias": {"min": 50, "max": 500, "unit": "Ohm"}}；'
                        "log=true 的维按 log10 空间扫（min/max 必须为正数，"
                        "不允许再给 step）"
                    ),
                    "additionalProperties": {
                        "type": "object",
                        "properties": {
                            "min": {"type": "number"},
                            "max": {"type": "number"},
                            "unit": {
                                "type": ["string", "null"],
                                "description": 'ADS 单位表达式（如 "Ohm"/"pF"），不带单位给 null',
                            },
                            "log": {
                                "type": "boolean",
                                "description": "按 log10 空间扫描（默认 false）",
                            },
                            "step": {
                                "type": "number",
                                "description": "sweep 步长（正数）；log 维不允许给",
                            },
                        },
                        "required": ["min", "max"],
                    },
                },
                "objectives": {
                    "type": "array",
                    "description": (
                        '优化目标，如 [{"expr": "dB(S(2,1))", '
                        '"direction": "maximize", "weight": 1.0, '
                        '"band": {"start": 2.3, "stop": 2.5, "unit": "GHz"}}]；'
                        "除 expr/direction/weight 外只接受 kind/band/at/at_hz/"
                        "at_unit/target/unit/comparator/threshold 这些提示键"
                    ),
                    "items": {
                        "type": "object",
                        "properties": _OPT_METRIC_ITEM_PROPERTIES(
                            {
                                "direction": {
                                    "type": "string",
                                    "enum": ["minimize", "maximize"],
                                },
                                "weight": {"type": "number", "description": "权重，默认 1.0"},
                            }),
                        "required": ["expr", "direction"],
                    },
                },
                "constraints": {
                    "type": "array",
                    "description": (
                        '可行域约束（v1 只做过滤、不参与目标），如 '
                        '[{"expr": "NF", "op": "<=", "value": 1.5, '
                        '"band": {"start": 2.3, "stop": 2.5, "unit": "GHz"}}]；'
                        "带 band 而不给 kind 时按 op 取带内最坏值（>= 看带内最低点，"
                        "<= 看带内最高点）；除 expr/op/value 外只接受与 objectives "
                        "相同的提示键"
                    ),
                    "items": {
                        "type": "object",
                        "properties": _OPT_METRIC_ITEM_PROPERTIES(
                            {
                                "op": {
                                    "type": "string",
                                    "description": "允许 >=、<=、>、<、==",
                                },
                                "value": {"type": "number"},
                            }),
                        "required": ["expr", "op", "value"],
                    },
                },
                "method": {
                    "type": "string",
                    "enum": ["sweep", "random", "bayes"],
                    "description": (
                        "选点策略：bayes（默认，GP 代理选点）/ "
                        "sweep（按 step 扫）/ random（随机基线）"
                    ),
                },
                "budget": {
                    "type": "object",
                    "description": (
                        "预算：max_sims 至少 2（要留出基线点+迭代）；"
                        "wall_clock_s 上限 14400 秒（4 小时）。不给就用配置默认"
                    ),
                    "properties": {
                        "max_sims": {"type": "integer", "minimum": 2},
                        "wall_clock_s": {
                            "type": "number", "minimum": 1, "maximum": 14400},
                    },
                },
                "seed": {
                    "type": "integer",
                    "description": (
                        "随机种子（可选，正整数）。不给则每次生成随机种子并记入"
                        "冻结 spec 的 seed：同样的 seed + 同样的 spec 才可复现，"
                        "不给 seed 的两次提交轨迹不同"
                    ),
                },
                "snap_standard_values": {
                    "type": "boolean",
                    "description": (
                        "达标后把最优点的电阻/电容/电感类参数吸附到 E 系列常用值"
                        "并补跑验证仿真（频率、长度等参数不动）。验证仍达标则采用"
                        "吸附值（工作区即持有可采购值）；E12 不达标自动退 E24 再验"
                        "一次；仍不达标则把连续最优值回写工作区。验证仿真是预算之外"
                        "的额外仿真，计入 progress.snap_verify_sims，结果见 snap 块。"
                        "不给则取配置 [optimization] snap_standard_values（默认 false，"
                        "不做吸附）"
                    ),
                },
                "snap_series": {
                    "type": "string",
                    "enum": ["E12", "E24"],
                    "description": (
                        "吸附起步系列（默认 E12，对应容差 10%）：按“先 E12，恶化才退"
                        " E24”的规则，E12 验证不达标时自动退到 E24（容差 5%，值更密）"
                        "再验一次；给 E24 则只试 E24"
                    ),
                },
            },
            "required": ["workspace", "library", "cell",
                         "parameter_space", "objectives"],
        },
    },
})
LOCAL_TOOLS = LOCAL_TOOLS | {"run_optimization"}
# 后端侧等待上限（秒）：真预算（max_sims / wall_clock_s）在优化作业内部执行，
# 这里只是 agent 侧兜底 —— 15000 = 作业墙钟硬上限 14400 + 600 收尾余量，
# 口径与 TIMEOUTS 既有条目一致（秒）。
TIMEOUTS["run_optimization"] = 15000

# ---------------------------------------------------------------------------
# 模式一：拓扑库检索、解析快评、设计搜索与确定性建图计划（2026-11-29 迭代 2）
# 全部为后端本地工具（不占 ADS 主线程）：解析结果仅用于预筛与解释，最终达标
# 签核必须走 ADS 仿真。
# ---------------------------------------------------------------------------
TOOLS.extend([
    {
        "type": "function",
        "function": {
            "name": "search_topologies",
            "description": (
                "按类别、标签、端口数、元件数上限或关键词检索内置常用射频拓扑库（本地只读，"
                "毫秒级，不占 ADS 主线程）。返回紧凑摘要与行为卡（直流通路/高频通路/元件数）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "class": {
                        "type": "string",
                        "description": "拓扑类别：section / matching / filter / attenuator / notch / feed / amplifier / interstage",
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "标签过滤列表（全部命中才返回），如 ['lowpass', 'matching']",
                    },
                    "ports": {"type": "integer", "description": "端口数（1 或 2）"},
                    "max_elements": {"type": "integer", "description": "非直通元件数上限"},
                    "max_series": {"type": "integer", "description": "串联臂元件数上限"},
                    "query": {"type": "string", "description": "名称/说明关键词（子串匹配）"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_topology",
            "description": (
                "获取单个拓扑条目的完整定义（变量范围/单位、闭式初值公式、行为卡、护栏与 "
                "ADS 建图配方）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "拓扑条目 ID，如 matching.l_lowpass、filter.lpf_3rd"},
                },
                "required": ["id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "evaluate_circuit",
            "description": (
                "使用纯 numpy 线性求解器（linsolve）毫秒级快评单个拓扑或自定义线性电路 IR，"
                "返回带内 S 参数摘要、稳定性判据（K/μ）与确定性指标评估。"
                "注意：解析结果仅用于预筛与解释（analytic_prescreen_only=true, ads_verified=false），"
                "不得冒充 ADS 仿真签核结论。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "topology_id": {"type": "string", "description": "拓扑条目 ID（与 circuit 二选一）"},
                    "values": {"type": "object", "description": "拓扑变量取值字典（按拓扑声明单位）"},
                    "seed_id": {"type": "string", "description": "可选：使用拓扑内置闭式初值公式 ID"},
                    "seed_context": {"type": "object", "description": "闭式初值上下文（SI 单位，如 f0, Zs, Zl）"},
                    "circuit": {"type": "object", "description": "自定义线性电路 IR（ads-agent-circuit-linear 0.1）"},
                    "band": {
                        "type": "object",
                        "description": "评估频段 {start_hz, stop_hz} 或 {start, stop, unit}",
                    },
                    "freqs_hz": {
                        "type": "array",
                        "items": {"type": "number"},
                        "description": "显式频率点列表（Hz，与 band 二选一）",
                    },
                    "n_points": {"type": "integer", "description": "频点数（默认 101，范围 5~2001）"},
                    "metrics": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "与 design_metrics 同口径的指标列表（expr/kind/band/comparator/threshold 等）",
                    },
                    "source_z0": {"type": "number", "description": "端口 1 参考阻抗（Ω，默认 50）"},
                    "load_z0": {"type": "number", "description": "端口 2 参考阻抗（Ω，默认 50）"},
                    "load_s1p": {
                        "type": ["string", "object"],
                        "description": "可选：固定负载 Touchstone S1P（路径字符串，或 {file, interp}）。接上后电路转单端口形态（端口 2 替换为负载），metrics 只能引用 S(1,1)；用于带实测天线/器件负载的匹配设计",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_design_search",
            "description": (
                "模式一核心工具：按目标频段、指标与约束自动检索拓扑库，对每个候选拓扑执行"
                "闭式初值 + 批量解析全局寻优 + 局部精修 + ±容差灵敏度核对 + 可选 E12/E24 吸附，"
                "给出 Top-K 对比表与可达域结论，并将完整候选 IR 落盘返回 search_id。"
                "解析结果仅用于预筛（ads_verified=false），选定候选后请用 generate_build_plan "
                "生成建图计划并交 ADS 仿真签核。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "band": {
                        "type": "object",
                        "description": "主频段 {start_hz, stop_hz} 或 {start, stop, unit}",
                    },
                    "objectives": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "优化目标列表：[{expr, direction: minimize|maximize, weight?, kind?, band?}]",
                    },
                    "constraints": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "约束列表：[{expr, op: >=|<=|>|<|==, value, kind?, band?}]",
                    },
                    "topology_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "显式限定待搜索的拓扑 ID 列表（可选）",
                    },
                    "classes": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "限定拓扑类别列表，如 ['matching', 'filter']",
                    },
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "ports": {"type": "integer", "description": "端口数（默认 2）"},
                    "max_elements": {"type": "integer", "description": "元件数上限"},
                    "source_z0": {"type": "number", "description": "源阻抗（Ω，默认 50）"},
                    "load_z0": {"type": "number", "description": "负载阻抗（Ω，默认 50）"},
                    "load_s1p": {
                        "type": ["string", "object"],
                        "description": "可选：固定负载 Touchstone S1P（路径字符串，或 {file, interp}）。接上后电路转单端口形态，objectives/constraints 只能引用 S(1,1)；用于带实测天线/器件负载的匹配设计",
                    },
                    "n_samples": {"type": "integer", "description": "每个拓扑的初筛采样数（默认 192，范围 16~2000）"},
                    "refine_rounds": {"type": "integer", "description": "局部缩盒精修轮数（默认 2，范围 0~5）"},
                    "tolerance_pct": {"type": "number", "description": "容差灵敏度扰动百分比（默认 5.0；0 关闭）"},
                    "snap_series": {"type": "string", "enum": ["E12", "E24"], "description": "可选 E 系列吸附"},
                    "allow_combinations": {"type": "boolean", "description": "是否启用多拓扑串联排列组合搜索（如匹配+陷波、滤波+匹配）"},
                    "max_stages": {"type": "integer", "description": "级联组合最大节数（1~3，默认 2；三节时两节组合保留约 1/4 名额给三元组）"},
                    "max_combinations": {"type": "integer", "description": "最多评估的组合数（默认 12，上限 48；含两节对与三节三元组）"},
                    "auto_escalate": {"type": "boolean", "description": "当拓扑库及组合判定 unreachable_in_library 时，自动升级到模式二（探索边界）"},
                    "ads_verify_top_k": {"type": "integer", "description": "可选：对前 N 名候选追加真实 ADS 网表仿真逐指标复核（无界面、不占 ADS 主线程）。复核通过的候选 ads_verified=true，可当作已签核结论引用；默认 0 关闭"},
                    "include_learned": {"type": "boolean", "description": "是否把用户习得拓扑库（learned_topologies）纳入检索（默认 true）"},
                    "top_k": {"type": "integer", "description": "返回的 Top 候选数（默认 5，范围 1~10）"},
                    "seed": {"type": "integer", "description": "随机种子（可选）"},
                },
                "required": ["band", "objectives"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "generate_build_plan",
            "description": (
                "把 run_design_search / run_boundary_exploration 的候选（search_id + rank）、"
                "拓扑条目（topology_id + values）或线性电路 IR 确定性转换为可直接交给 "
                "build_schematic 的建图计划（instances / connections / variables / S_Param），"
                "避免手写坐标与引脚出错。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "search_id": {"type": "string", "description": "run_design_search 或 run_boundary_exploration 返回的 search_id（与 topology_id/circuit 三选一）"},
                    "rank": {"type": "integer", "description": "候选名次（从 1 开始，默认 1，配合 search_id 使用）"},
                    "topology_id": {"type": "string", "description": "拓扑条目 ID"},
                    "values": {"type": "object", "description": "拓扑变量取值字典"},
                    "circuit": {"type": "object", "description": "线性电路 IR 字典"},
                    "parameterize_vars": {"type": "boolean", "description": "是否生成 VAR 参数化块（默认 true，便于后续 run_optimization）"},
                    "sim_band": {"type": "object", "description": "可选：自动附加 S_Param 控制器频段 {start_hz, stop_hz}"},
                    "n_points": {"type": "integer", "description": "S_Param 扫频点数（默认 201）"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "explain_rf_effects",
            "description": (
                "查询射频基本元件与支路物理效应理论卡（12 种串联/并联 R/L/C/LC/LR/馈电扼流配置）："
                "直流通路、低频/高频效应、相位超前/滞后特性，以及会导致信号短路分流或阻断进入后级的风险。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "可选：元件/拓扑关键词（中英文均可，如 'shunt_L'、'大电感'、'相位'；留空返回全部 12 张卡）"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_circuit_invariants",
            "description": (
                "对线性电路 IR 或拓扑执行 7 项射频信号通路物理护栏检查：信号连通性、带内并联高阻"
                "（防分流短路）、带内串联低阻（防大电感/小电容阻断信号）、直流通路连续性、"
                "馈电谐振低于频带、器件自谐振 SRF 提醒、有源稳定因子 K/μ。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "circuit": {"type": "object", "description": "线性电路 IR 字典（与 topology_id 二选一）"},
                    "topology_id": {"type": "string", "description": "拓扑条目 ID"},
                    "values": {"type": "object", "description": "拓扑变量取值字典"},
                    "band": {"type": "object", "description": "工作频段 {start_hz, stop_hz} 或 {start, stop, unit}"},
                    "z0": {"type": "number", "description": "参考阻抗（Ω，默认 50）"},
                    "require_dc_path": {"type": "boolean", "description": "是否强制要求直流通路连续（默认 false）"},
                    "check_srf": {"type": "boolean", "description": "是否检查实用贴片 SRF 经验上限（默认 true）"},
                    "active_stability": {"type": "boolean", "description": "是否检查全带无条件稳定 K>1 且 μ>1（默认 false）"},
                },
                "required": ["band"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_boundary_exploration",
            "description": (
                "模式二（探索边界）核心工具：当常用拓扑库及其排列组合无法达标、或用户开启探索边界模式时，"
                "按文法在信号链（或可选 S2P 器件骨架）上生成 2~8 元件陌生拓扑，先用物理信号通路护栏"
                "过滤掉会阻断或短路信号的结构，再批量解析寻优与容差灵敏度核对，输出按元件数统计的"
                "可达域包络（envelope_by_n_elements）与 Top-K 候选（落盘 search_id=expl_*，可直转 generate_build_plan）。"
                "解析结果仅用于预筛（ads_verified=false），最终达标以 ADS 仿真签核为准。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "band": {"type": "object", "description": "主频段 {start_hz, stop_hz} 或 {start, stop, unit}"},
                    "objectives": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "优化目标列表：[{expr, direction: minimize|maximize, weight?, kind?, band?}]",
                    },
                    "constraints": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "约束列表：[{expr, op: >=|<=|>|<|==, value, kind?, band?}]",
                    },
                    "min_elements": {"type": "integer", "description": "最小元件数（默认 2）"},
                    "max_elements": {"type": "integer", "description": "最大元件数（默认 5，硬上限 8）"},
                    "max_structures": {"type": "integer", "description": "最多探索的拓扑结构数（默认 36，上限 500）"},
                    "n_samples": {"type": "integer", "description": "每种结构的初筛采样数（默认 96）"},
                    "refine_rounds": {"type": "integer", "description": "局部精修轮数（默认 2）"},
                    "tolerance_pct": {"type": "number", "description": "±容差灵敏度扰动百分比（默认 5.0）"},
                    "allow_lossy": {"type": "boolean", "description": "是否允许引入损耗电阻节（默认 false）"},
                    "require_dc_path": {"type": "boolean", "description": "是否强制要求直流通路连续（默认 false）"},
                    "skeleton_s2p": {"type": "string", "description": "可选：嵌入信号链中的 S2P 器件文件路径"},
                    "source_z0": {"type": "number", "description": "源阻抗（Ω，默认 50）"},
                    "load_z0": {"type": "number", "description": "负载阻抗（Ω，默认 50）"},
                    "snap_series": {"type": "string", "enum": ["E12", "E24"], "description": "可选 E 系列吸附"},
                    "top_k": {"type": "integer", "description": "返回 Top 候选数（默认 5）"},
                    "ads_verify_top_k": {"type": "integer", "description": "可选：对前 N 名候选追加真实 ADS 网表仿真逐指标复核（无界面、不占 ADS 主线程）。复核通过的候选 ads_verified=true；默认 0 关闭"},
                    "seed": {"type": "integer", "description": "随机种子（可选）"},
                },
                "required": ["band", "objectives"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_learned_topology",
            "description": (
                "将模式二探索得到（并经复核）的新结构沉淀到用户数据目录的习得拓扑库"
                "（data_root/learned_topologies/，status=draft，自动生成行为卡与建图配方），"
                "供后续模式一直接检索复用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "search_id": {"type": "string", "description": "探索作业 search_id（expl_* 或 srch_*，与 circuit 二选一）"},
                    "rank": {"type": "integer", "description": "候选名次（从 1 开始，默认 1）"},
                    "circuit": {"type": "object", "description": "自定义线性电路 IR（与 search_id 二选一）"},
                    "id": {"type": "string", "description": "新拓扑 ID（如 learned.custom_notch_match）"},
                    "name": {"type": "string", "description": "中文名称"},
                    "class": {"type": "string", "description": "类别：matching / filter / notch / section / attenuator / feed / interstage"},
                    "summary": {"type": "string", "description": "简要说明"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "rf_physical_limits",
            "description": (
                "查询射频物理极限的闭式计算（本地只读，毫秒级）：Bode-Fano 匹配极限"
                "（给定负载 R+C/R+L 四种形态与频带，理论上最好能做到多小的带内反射，"
                "及给定允许反射时的最大相对带宽）、巴特沃斯/切比雪夫滤波器的阶数-衰减"
                "闭式（含反推最小阶数）、以及由器件 s2p 或 FET 小信号参数计算 MAG/MSG"
                "增益上限。用于在设计前判断指标是否物理可达、给可达域结论提供理论参照——"
                "解析预筛结论，最终仍以 ADS 仿真签核。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": ["bode_fano", "max_fractional_bw", "filter_order",
                                 "best_filter_order", "max_available_gain"],
                        "description": "极限类型：bode_fano=给定负载与频带的理论最小反射；"
                                       "max_fractional_bw=给定允许反射的最大相对带宽；"
                                       "filter_order=巴特沃斯/切比雪夫衰减闭式；"
                                       "best_filter_order=反推满足要求的最小阶数；"
                                       "max_available_gain=器件 MAG/MSG 上限",
                    },
                    "load_kind": {"type": "string", "enum": ["parallel_rc", "series_rc", "parallel_rl", "series_rl"],
                                  "description": "bode_fano/max_fractional_bw 必填：负载形态"},
                    "r": {"type": "number", "description": "bode_fano/max_fractional_bw 必填：负载电阻（Ω）"},
                    "c_or_l": {"type": "number", "description": "bode_fano/max_fractional_bw 必填：负载电抗元件值（C 单位 F，L 单位 H）"},
                    "band": {"type": "object", "description": "bode_fano 必填：频带 {start_hz, stop_hz} 或 {start, stop, unit}"},
                    "gamma_max": {"type": "number", "description": "max_fractional_bw 必填：允许的带内反射模值（0~1）"},
                    "f0_hz": {"type": "number", "description": "max_fractional_bw 可选：中心频率（串联 RC / 并联 RL 的 ω² 权形态需要）"},
                    "response": {"type": "string", "enum": ["butterworth", "chebyshev"],
                                 "description": "filter_order/best_filter_order 必填：原型类型"},
                    "order": {"type": "integer", "description": "filter_order 必填：滤波器阶数"},
                    "omega_ratio": {"type": "number", "description": "filter_order/best_filter_order 必填：阻带边沿与截止频率之比（>1）"},
                    "attenuation_db": {"type": "number", "description": "best_filter_order 必填：要求的阻带衰减（dB 正数）"},
                    "ripple_db": {"type": "number", "description": "chebyshev 通带纹波（dB，默认 0.1）"},
                    "s2p_file": {"type": "string", "description": "max_available_gain 二选一：器件 s2p 文件路径"},
                    "freqs_hz": {"type": "array", "items": {"type": "number"},
                                 "description": "max_available_gain 的频点列表（Hz）"},
                    "fet_params": {"type": "object",
                                   "description": "max_available_gain 二选一：FET3 小信号参数 {gm,gds,cgs,cgd,cds,tau}（SI 单位）"},
                },
                "required": ["kind"],
            },
        },
    },
])
LOCAL_TOOLS = LOCAL_TOOLS | {
    "search_topologies", "get_topology", "evaluate_circuit",
    "run_design_search", "generate_build_plan",
    "explain_rf_effects", "check_circuit_invariants",
    "run_boundary_exploration", "save_learned_topology",
    "rf_physical_limits",
}
TIMEOUTS["search_topologies"] = 30
TIMEOUTS["get_topology"] = 30
TIMEOUTS["evaluate_circuit"] = 60
TIMEOUTS["run_design_search"] = 300
TIMEOUTS["generate_build_plan"] = 30
TIMEOUTS["explain_rf_effects"] = 30
TIMEOUTS["check_circuit_invariants"] = 60
TIMEOUTS["rf_physical_limits"] = 30


def rf_physical_limits_handler(args: dict) -> dict:
    """rf_physical_limits 本地入口：分发到 backend/rf_limits.py 的各 handler。

    kind 决定参数集；参数缺失/非法时返回带原因的中文 error，不抛异常。
    """
    import rf_limits as rl

    if not isinstance(args, dict):
        return {"error": "rf_physical_limits 参数必须是 JSON 对象"}
    kind = str(args.get("kind") or "").strip()
    handlers = {
        "bode_fano": rl.bode_fano_limit_handler,
        "max_fractional_bw": rl.max_fractional_bw_handler,
        "filter_order": rl.filter_attenuation_handler,
        "best_filter_order": rl.best_order_handler,
        "max_available_gain": rl.max_available_gain_handler,
    }
    fn = handlers.get(kind)
    if fn is None:
        return {"error": f"未知 kind {kind!r}；可用：{', '.join(sorted(handlers))}"}
    return fn(args)
TIMEOUTS["run_boundary_exploration"] = 600
TIMEOUTS["save_learned_topology"] = 30


def generate_build_plan_handler(args: dict) -> dict:
    """generate_build_plan 本地入口：search_id+rank / topology_id+values / circuit → build_schematic 计划。"""
    import design_search
    import ir_to_ads

    if not isinstance(args, dict):
        return {"error": "generate_build_plan 参数必须是 JSON 对象"}

    param_vars = bool(args.get("parameterize_vars", True))
    sim_band = args.get("sim_band")
    n_points = int(args.get("n_points") or 201)

    try:
        search_id = str(args.get("search_id") or "").strip()
        if search_id:
            rank = int(args.get("rank") or 1)
            cand = design_search.get_search_candidate(search_id, rank=rank)
            if not cand:
                return {"error": f"找不到 search_id={search_id!r} 第 {rank} 名候选"}
            ir = cand.get("ir")
            if not isinstance(ir, dict):
                return {"error": f"候选记录缺少有效电路 IR（search_id={search_id!r}, rank={rank}）"}
            if sim_band is None:
                rec = design_search.load_search_result(search_id) or {}
                sim_band = (rec.get("spec") or {}).get("band")
            plan = ir_to_ads.ir_to_build_plan(
                ir, parameterize_vars=param_vars, sim_band=sim_band,
                n_points=n_points, ads_build=cand.get("ads_build"))
            return {
                "ok": True,
                "source": {"search_id": search_id, "rank": rank,
                           "topology_id": cand.get("topology_id")},
                "plan": plan,
            }

        topology_id = str(args.get("topology_id") or "").strip()
        if topology_id:
            plan = ir_to_ads.topology_to_build_plan(
                topology_id, values=args.get("values"),
                parameterize_vars=param_vars, sim_band=sim_band,
                n_points=n_points)
            return {"ok": True, "source": {"topology_id": topology_id}, "plan": plan}

        circuit = args.get("circuit")
        if isinstance(circuit, dict):
            plan = ir_to_ads.ir_to_build_plan(
                circuit, parameterize_vars=param_vars, sim_band=sim_band,
                n_points=n_points)
            return {"ok": True, "source": {"circuit": circuit.get("name") or "custom"}, "plan": plan}

        return {"error": "请提供 search_id、topology_id 或 circuit 三者之一"}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"生成建图计划失败：{type(exc).__name__}: {exc}"}


def _new_optimization_job(spec: dict):
    """构造 OptimizationJob（backend/optimization_job.py，Agent A 提供）。

    延迟 import：模块缺失/未就绪时由调用方给出可操作的中文错误，而不是把
    ImportError 直接抛给模型。冻结时机对齐 A 的标准模式（见 opt_orchestrator
    的作业入口：freeze_spec → OptimizationJob(frozen)）——契约 §2 要求 spec
    提交即冻结（sha256 + frozen_at 写进 spec，事后任何改动都能被 verify_spec
    发现），所以构造前先冻结。构造签名若再有出入，只需对齐这一处。
    """
    import optimization_job
    return optimization_job.OptimizationJob(optimization_job.freeze_spec(spec))


def _opt_normalize_band(label: str, band) -> tuple[dict | None, str | None]:
    """band 提示键 → 规范化的 {start_hz, stop_hz}；返回 (band 或 None, 错误文案)。

    两种写法：{start, stop, unit}（unit 必填，否则数值会被默认当成 Hz——
    "2.3~2.5 Hz" 几乎一定是漏写了单位）与 {start_hz, stop_hz}。先校验形状、
    均为正、start < stop，再交给 design_job.normalize_band 做换算（单位别名
    与倍率只有它一份实现）。不规范成 start_hz/stop_hz 的话，下游
    design_metrics.evaluate 不认，带内指标会整体判 unknown。
    """
    import math

    import design_job

    if band is None:
        return None, None
    if not isinstance(band, dict):
        return None, (f"{label} 必须是对象 {{start, stop, unit}} 或 "
                      f"{{start_hz, stop_hz}}（收到 {band!r}）")
    keys = set(band)
    unit_form = keys & set(_OPT_BAND_KEYS_UNIT_FORM)
    hz_form = keys & set(_OPT_BAND_KEYS_HZ_FORM)
    unknown = sorted(keys - set(_OPT_BAND_KEYS_UNIT_FORM)
                     - set(_OPT_BAND_KEYS_HZ_FORM))
    if unknown:
        return None, (f"{label} 含不认识的键 {unknown}（只接受 {{start, stop, unit}} "
                      f"或 {{start_hz, stop_hz}}）")
    if unit_form and hz_form:
        return None, (f"{label} 不能混用两种写法：{{start, stop, unit}} 与 "
                      f"{{start_hz, stop_hz}} 只能选一种")
    for key in ("unit", "start", "stop", "start_hz", "stop_hz"):
        if key not in keys or key == "unit":
            continue
        value = band[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not math.isfinite(float(value)):
            return None, f"{label}.{key} 必须是有限数值（收到 {value!r}）"
    if hz_form:
        if keys != {"start_hz", "stop_hz"}:
            return None, f"{label} 用 {{start_hz, stop_hz}} 时两个键都要给"
        start, stop = float(band["start_hz"]), float(band["stop_hz"])
    else:
        if not {"start", "stop"} <= keys:
            return None, f"{label} 用 {{start, stop, unit}} 时 start/stop 都要给"
        unit = band.get("unit")
        if not isinstance(unit, str) or not design_job.canonical_freq_unit(unit):
            return None, (f"{label} 用 {{start, stop}} 时必须给频率单位 unit"
                          f"（Hz/kHz/MHz/GHz/THz，如 \"GHz\"；收到 {unit!r}）"
                          "—— 不给单位数值会按 Hz 解释")
        start, stop = float(band["start"]), float(band["stop"])
    if not (start > 0 and stop > 0):
        return None, f"{label} 的起止频率必须均为正数（收到 {start:g} ~ {stop:g}）"
    if not start < stop:
        return None, f"{label} 要求 start < stop（收到 {start:g} ~ {stop:g}）"
    normalized = design_job.normalize_band(band)
    if not normalized or normalized.get("start_hz") is None \
            or normalized.get("stop_hz") is None:
        return None, f"{label} 无法换算成 Hz（收到 {band!r}）"
    return {"start_hz": float(normalized["start_hz"]),
            "stop_hz": float(normalized["stop_hz"])}, None


def _opt_metric_hints(label: str, item: dict, base_keys: set,
                      direction=None) -> tuple[dict, str | None]:
    """条目里的指标提示键 → 写进冻结 spec 的提示键字典；返回 (hints, 错误文案)。

    base_keys 是该条目角色的基础字段（目标 expr/direction/weight，约束
    expr/op/value）。只认 base_keys + _OPT_METRIC_KINDS 对应的 kind 词表 +
    optimization_job.METRIC_HINT_KEYS（= opt_orchestrator._METRIC_HINT_KEYS，
    编排器实际消费的清单）；出现清单外的键直接报错并列出允许的键 ——
    以前按白名单重建条目、其余静默丢弃，band/kind 就是这样丢的，验收作业
    实际优化的是全扫频均值（2026-11-29 地基修复 A1）。值为 None 的提示键
    按未给处理。
    """
    import math

    import design_job
    from optimization_job import METRIC_HINT_KEYS

    hints: dict = {}
    base = set(base_keys)
    unknown = sorted(set(item) - base - set(METRIC_HINT_KEYS))
    if unknown:
        return {}, (f"{label} 含不认识的键 {unknown}（允许的键："
                    f"{sorted(base | set(METRIC_HINT_KEYS))}）")

    def _number(key: str) -> float | None:
        value = item.get(key)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not math.isfinite(float(value)):
            raise ValueError(f"{label}.{key} 必须是有限数值（收到 {value!r}）")
        return float(value)

    def _text(key: str) -> str | None:
        value = item.get(key)
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{label}.{key} 必须是非空字符串（收到 {value!r}）")
        return value.strip()

    try:
        kind = _text("kind")
        if kind is not None and kind not in _OPT_METRIC_KINDS:
            raise ValueError(f"{label}.kind 只接受 {'、'.join(_OPT_METRIC_KINDS)}"
                             f"（收到 {kind!r}）")
        band, error = _opt_normalize_band(f"{label}.band", item.get("band"))
        if error is not None:
            return {}, error
        band_unit = ""
        if isinstance(item.get("band"), dict):
            band_unit = str(item["band"].get("unit") or "").strip()
        at = _number("at")
        at_hz = _number("at_hz")
        if at_hz is not None and at_hz <= 0:
            raise ValueError(f"{label}.at_hz 必须是正数（收到 {at_hz!r}）")
        at_unit = _text("at_unit")
        if at_unit is not None and not design_job.canonical_freq_unit(at_unit):
            raise ValueError(f"{label}.at_unit 只接受频率单位 Hz/kHz/MHz/GHz/THz"
                             f"（收到 {at_unit!r}）")
        if at is not None and at_unit is None:
            if not band_unit:
                raise ValueError(f"{label} 的 at 需要配 at_unit（如 \"GHz\"），"
                                 "或改用 at_hz 直接给 Hz")
            at_unit = band_unit          # 与 band 同一单位，省得重复写
        target = _number("target")
        threshold = _number("threshold")
        unit = _text("unit")
        comparator = _text("comparator")
    except ValueError as exc:
        return {}, str(exc)

    # 生效口径与编排器 _metric_spec 的默认规则一致，用来做必填项交叉校验。
    effective = kind
    if effective is None:
        if at is not None or at_hz is not None:
            effective = "value_at"
        elif band is not None:
            effective = "min_in_band" if direction == "maximize" else "max_in_band"
        else:
            effective = "mean_in_band"
    if effective == "value_at" and at_hz is None and at is None:
        return {}, (f"{label} 的 value_at 指标需要 at_hz，或 at + at_unit"
                    "（如 at=2.4, at_unit=\"GHz\"）—— 缺了只能得到 unknown")
    if effective == "bandwidth_above" and threshold is None:
        return {}, f"{label} 的 bandwidth_above 指标需要 threshold（纵轴门限）"

    for key, value in (("kind", kind), ("band", band), ("at", at), ("at_hz", at_hz),
                       ("at_unit", at_unit), ("target", target), ("unit", unit),
                       ("comparator", comparator), ("threshold", threshold)):
        if value is not None:
            hints[key] = value
    return hints, None


def _validate_run_optimization_args(args, opt_cfg: dict):
    """校验并规范化 run_optimization 参数。

    返回 (spec, None) 或 (None, 错误文案)。纯本地检查，绝不在这里发起任何
    ADS 调用 —— 不合格的提交应当一句中文说清怎么改，绝不白开作业。
    """
    if not isinstance(args, dict):
        return None, "run_optimization 的参数必须是一个对象（JSON object）"

    from optimization_job import SNAP_SERIES, new_seed, objective_weight

    def _need_str(key: str):
        value = args.get(key)
        return value.strip() if isinstance(value, str) and value.strip() else None

    # 设计引用：同既有写工具的口径 —— 缺了就指路 get_workspace_info，不猜。
    workspace = _need_str("workspace")
    if not workspace:
        return None, ("必须给出 workspace：先调 get_workspace_info 拿到当前"
                      "工作区，把它的路径/名称原样传进来，不要凭记忆编造")
    library = _need_str("library")
    if not library:
        return None, ("必须给出 library：设计所在的（可写）库名；可用 "
                      "get_workspace_info 或 list_designs 确认")
    cell = _need_str("cell")
    if not cell:
        return None, ("必须给出 cell：要优化的设计名；可先用 list_designs "
                      "查看库里有哪些 cell")
    view = _need_str("view") or "schematic"

    # 参数空间：非空字典，每维 {min, max, unit?, log?, step?}
    raw_space = args.get("parameter_space")
    if not isinstance(raw_space, dict) or not raw_space:
        return None, ("parameter_space 必须是非空字典：{VAR名: {min, max, "
                      "unit?, log?, step?}}，至少给一个真正要扫的连续变量")
    space = {}
    for name, dim in raw_space.items():
        label = f"parameter_space[{name!r}]"
        if not isinstance(dim, dict):
            return None, f"{label} 必须是对象（{{min, max, ...}}）"
        low, high = dim.get("min"), dim.get("max")
        for side, value in (("min", low), ("max", high)):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None, f"{label}.{side} 必须是数值（收到 {value!r}）"
        if not low < high:
            return None, f"{label} 要求 min < max（收到 {low} ~ {high}）"
        log_dim = dim.get("log", False)
        if not isinstance(log_dim, bool):
            return None, f"{label}.log 只接受 true/false（收到 {log_dim!r}）"
        step = dim.get("step")
        if step is not None:
            if isinstance(step, bool) or not isinstance(step, (int, float)) \
                    or step <= 0:
                return None, f"{label}.step 必须是正数（收到 {step!r}）"
            if log_dim:
                return None, (f"{label} 是 log 维：按 log10 空间扫描，不能与 "
                              "step 同用（要等步长就把 log 设为 false）")
        if log_dim and low <= 0:
            return None, (f"{label} 是 log 维：min/max 必须为正数"
                          f"（收到 {low} ~ {high}）")
        unit = dim.get("unit")
        if unit is not None and not isinstance(unit, str):
            return None, (f"{label}.unit 必须是字符串（ADS 单位表达式）"
                          f"或 null（收到 {unit!r}）")
        space[str(name)] = {"min": low, "max": high, "unit": unit,
                            "log": log_dim, "step": step}

    # 目标：非空数组，每项 {expr, direction, weight?}
    raw_objectives = args.get("objectives")
    if not isinstance(raw_objectives, list) or not raw_objectives:
        return None, ("objectives 必须是非空数组：[{expr, direction, weight?}]，"
                      "direction 取 minimize / maximize")
    objectives = []
    for i, item in enumerate(raw_objectives):
        if not isinstance(item, dict):
            return None, f"objectives[{i}] 必须是对象（{{expr, direction, weight?}}）"
        expr = item.get("expr")
        if not isinstance(expr, str) or not expr.strip():
            return None, f"objectives[{i}].expr 必须是非空字符串（数据集表达式）"
        direction = item.get("direction")
        if direction not in ("minimize", "maximize"):
            return None, (f"objectives[{i}].direction 只接受 minimize / "
                          f"maximize（收到 {direction!r}）")
        weight = item.get("weight", 1.0)
        try:
            weight = objective_weight(weight)
        except ValueError:
            return None, f"objectives[{i}].weight 必须是有限的非负数值（收到 {weight!r}）"
        # 指标提示键（band/kind/at/...）：透传并校验，不认识的键报错（A1）
        hints, error = _opt_metric_hints(
            f"objectives[{i}]", item, {"expr", "direction", "weight"}, direction)
        if error is not None:
            return None, error
        objectives.append({"expr": expr.strip(), "direction": direction,
                           "weight": weight, **hints})

    # 约束：可选数组，每项 {expr, op, value}（v1 仅作可行域过滤）
    raw_constraints = args.get("constraints") or []
    if not isinstance(raw_constraints, list):
        return None, "constraints 必须是数组：[{expr, op, value}]"
    constraints = []
    for i, item in enumerate(raw_constraints):
        if not isinstance(item, dict):
            return None, f"constraints[{i}] 必须是对象（{{expr, op, value}}）"
        expr = item.get("expr")
        if not isinstance(expr, str) or not expr.strip():
            return None, f"constraints[{i}].expr 必须是非空字符串"
        op = item.get("op")
        if op not in _OPT_CONSTRAINT_OPS:
            return None, (f"constraints[{i}].op 只接受 "
                          f"{'、'.join(_OPT_CONSTRAINT_OPS)}（收到 {op!r}）")
        value = item.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None, f"constraints[{i}].value 必须是数值（收到 {value!r}）"
        hints, error = _opt_metric_hints(
            f"constraints[{i}]", item, {"expr", "op", "value"})
        if error is not None:
            return None, error
        constraints.append({"expr": expr.strip(), "op": op,
                            "value": float(value), **hints})

    method = args.get("method") or "bayes"
    if method not in ("sweep", "random", "bayes"):
        return None, f"method 只接受 sweep / random / bayes（收到 {method!r}）"

    budget_raw = args.get("budget") or {}
    if not isinstance(budget_raw, dict):
        return None, "budget 必须是对象：{max_sims?, wall_clock_s?}"
    max_sims = budget_raw.get("max_sims")
    if max_sims is None:
        max_sims = opt_cfg.get("max_sims")
    if isinstance(max_sims, bool) or not isinstance(max_sims, int) or max_sims < 2:
        return None, ("budget.max_sims 必须是 >=2 的整数：每个作业至少要覆盖"
                      f"基线点+一次迭代的真实仿真（收到 {max_sims!r}）")
    wall_clock_s = budget_raw.get("wall_clock_s")
    if wall_clock_s is None:
        wall_clock_s = opt_cfg.get("wall_clock_s")
    if isinstance(wall_clock_s, bool) \
            or not isinstance(wall_clock_s, (int, float)) \
            or not 0 < wall_clock_s <= _OPT_WALL_CLOCK_MAX_S:
        return None, (f"budget.wall_clock_s 必须是 0 < 值 <= "
                      f"{_OPT_WALL_CLOCK_MAX_S} 的数值（收到 {wall_clock_s!r}）")

    seed = args.get("seed")
    if seed is not None and (isinstance(seed, bool) or not isinstance(seed, int)):
        return None, f"seed 必须是整数（收到 {seed!r}）"
    if seed is None:
        # 未给 seed：生成非常量种子并记入冻结 spec（A4）。以前缺省按 0，
        # 同一份 spec 的轨迹完全确定，盘上多个作业的点逐一相同。
        seed = new_seed()

    # 吸附开关（A3）：缺省取 [optimization] snap_standard_values（默认 false
    # = 旧行为）；系列默认 E12。生效值一律写进冻结 spec，事后可复现。
    snap_on = args.get("snap_standard_values")
    if snap_on is None:
        snap_on = bool(opt_cfg.get("snap_standard_values", False))
    if not isinstance(snap_on, bool):
        return None, f"snap_standard_values 只接受 true/false（收到 {snap_on!r}）"
    snap_series = args.get("snap_series")
    if snap_series is None:
        snap_series = str(opt_cfg.get("snap_series") or "E12")
    if not isinstance(snap_series, str) or snap_series.strip().upper() not in SNAP_SERIES:
        return None, (f"snap_series 只接受 {' / '.join(SNAP_SERIES)}"
                      f"（收到 {snap_series!r}）")

    spec = {
        "workspace": workspace, "library": library, "cell": cell, "view": view,
        "parameter_space": space, "objectives": objectives,
        "constraints": constraints, "method": method,
        "budget": {"max_sims": int(max_sims),
                   "wall_clock_s": float(wall_clock_s)},
        "seed": int(seed),
        "snap_standard_values": snap_on,
        "snap_series": snap_series.strip().upper(),
    }
    return spec, None


def _opt_job_summary(job) -> dict:
    """把 OptimizationJob 收敛成回给模型的摘要 dict（契约 §1.5 handler 约定）。

    完整 points 历史留在作业落盘里，只回尾部若干条 —— 既保住上下文预算，
    也逼着模型只引用作业内的新鲜仿真结论。

    另带 seed（复现用，冻结在 spec 里）与 snap（E 系列吸附记录；未启用/
    未触发为 None）：吸附采用后工作区持有的是吸附值而不是连续最优，模型
    必须能从 snap 块看到最终留在工作区里的是哪个点（final_point_id）。
    """
    import copy

    points = list(getattr(job, "points", None) or [])
    progress = dict(getattr(job, "progress", None) or {})
    best_point = None
    best_id = progress.get("best_point_id")
    if best_id:
        best_point = next((p for p in points
                           if p.get("point_id") == best_id), None)
    spec = getattr(job, "spec", None) or {}
    snap = getattr(job, "snap", None)
    return {
        "job_id": str(getattr(job, "job_id", "") or ""),
        "state": str(getattr(job, "state", "") or "unknown"),
        "stop_reason": getattr(job, "stop_reason", None),
        "partial": bool(getattr(job, "partial", False)),
        "progress": progress,
        "best_point": best_point,
        "points_tail": points[-_OPT_POINTS_TAIL:],
        "n_points": len(points),
        "seed": spec.get("seed"),
        "snap": copy.deepcopy(snap) if isinstance(snap, dict) else None,
        "spec_sha256": str(getattr(job, "spec_sha256", "")
                           or spec.get("spec_sha256", "")),
    }


def run_optimization_handler(cfg: dict, args: dict, job_id: str = "",
                             cancel_event=None, *, on_job_state=None) -> dict:
    """run_optimization 的本地执行入口（后端本地工具，不派发到 ADS）。

    流程（契约 §1.5 handler 约定 / §3 状态与取消语义）：
      1. 纯本地参数校验，不合格直接回中文 error，不开作业；
      2. 后台线程跑 opt_orchestrator.run_opt_job(job, config, cancel_event)
         （契约 §1.3 冻结签名；真预算 max_sims / wall_clock_s 在作业内部，
         线程模式同 design_service 的编排方式）；
      3. 主线程等待工作线程完成，转发轮次取消；超出后端等待上限时请求
         取消，返回 wait_timeout，正在执行的步骤在安全边界收尾；
      4. 回 job 摘要：state / stop_reason / progress / best_point /
         points_tail / partial（+job_id / spec_sha256 / seed / snap / ok）。

    cancel_event 是可选的轮次取消事件。on_job_state 在派发、等待超时和工作
    线程退出时报告作业实际 ID。job_id 保留给既有验收调用方，作业 ID 由
    OptimizationJob 生成。
    """
    import threading

    import config as config_mod

    opt_cfg = config_mod.optimization_cfg()
    if opt_cfg.get("warnings"):
        log.warning("[optimization] 配置告警: %s", "; ".join(opt_cfg["warnings"]))
    # spec 提交即冻结（契约 §2：objectives/constraints/parameter_space 不可变，
    # 改 = 新作业）；run_cfg 带给编排器：backend 全量 cfg + [optimization] 读值。
    try:
        spec, error = _validate_run_optimization_args(args, opt_cfg)
        if error is not None:
            return {"error": error}
        job = _new_optimization_job(spec)
    except Exception as e:  # noqa: BLE001 —— 模块缺失/构造失败都要说人话
        log.error("run_optimization 无法创建优化作业: %s: %s",
                  type(e).__name__, e)
        return {"error": f"无法创建优化作业（optimization_job 模块未就绪？）："
                         f"{type(e).__name__}: {e}"}

    # 编排器调用约定（opt_orchestrator.resolve_config / _default_executor）：
    #   config["cfg"] = tools 配置（默认 executor 执行 set_design_variables /
    #     run_simulation 等 ADS 工具要用）；execute 缺它会直接报错；
    #   max_sims / batch_k / wall_clock_s / stale_batches / enable_bayes 平铺
    #     在顶层（resolve_config 只读顶层，不认嵌套段）；
    #   再附一份 "optimization"（去掉 warnings）便于 provenance/诊断溯源。
    opt_only = {k: v for k, v in opt_cfg.items() if k != "warnings"}
    run_cfg: dict = {"cfg": dict(cfg or {})}
    run_cfg.update(opt_only)
    run_cfg["optimization"] = opt_only
    orch_cancel = threading.Event()
    if cancel_event is not None and cancel_event.is_set():
        orch_cancel.set()
    thread_error: list = []

    def _run() -> None:
        try:
            import opt_orchestrator

            opt_orchestrator.run_opt_job(job, run_cfg, orch_cancel)
        except Exception as e:  # noqa: BLE001 —— 线程内异常装盒回传主线程
            thread_error.append(f"{type(e).__name__}: {e}")
            log.exception("优化编排器异常 job_id=%s",
                          getattr(job, "job_id", ""))
        finally:
            if on_job_state:
                on_job_state(job.job_id, "settled")

    worker = threading.Thread(target=_run, name="opt-orchestrator", daemon=True)
    if on_job_state:
        on_job_state(job.job_id, "running")
    try:
        worker.start()
    except RuntimeError:
        if on_job_state:
            on_job_state(job.job_id, "settled")
        raise

    wait_timeout = False
    deadline = time.monotonic() + timeout_for(cfg, "run_optimization")
    while worker.is_alive():
        if cancel_event is not None and cancel_event.is_set():
            orch_cancel.set()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            wait_timeout = True
            orch_cancel.set()
            if on_job_state:
                on_job_state(job.job_id, "cancel_requested")
            break
        worker.join(timeout=min(_OPT_POLL_INTERVAL_S, remaining))

    summary = _opt_job_summary(job)
    if wait_timeout:
        summary["wait_timeout"] = True
        summary["partial"] = True
        summary["note"] = ("已超过后端等待上限并请求取消，当前步骤在安全边界收尾；"
                           "以上只是部分结果，不得当作完整结论引用")
    if thread_error:
        summary["error"] = f"优化编排器异常：{thread_error[0]}"
    elif getattr(job, "error", None):
        summary["error"] = str(job.error)
    if getattr(job, "stop_detail", None):
        summary["stop_detail"] = str(job.stop_detail)
    best = summary["best_point"] or {}
    has_feasible_best = best.get("feasible") is True and best.get("objective") is not None
    if summary["state"] == "done" and not wait_timeout and not has_feasible_best:
        summary.setdefault("error", "优化已结束，未找到满足约束且指标可验证的方案。")
    summary["ok"] = (summary["state"] == "done" and not summary["partial"]
                      and has_feasible_best and not summary.get("error"))
    return summary


# ---------------------------------------------------------------------------
# 兼容性快照（2026-11-28 追加）：agent._system_prompt 每回合调用
# tools_mod.compat_snapshot(cfg) 生成「非 2027 环境提示词附注」的依据，
# 但此前本模块没有这个函数，AttributeError 被吞 → 附注永不生效，这里补齐。
# 有意放在文件末尾追加、不动上方既有代码；os/adscompat/paths 三个依赖
# 也就近在这里导入（模块级任意位置的 import 合法，执行先于任何调用）。
# ---------------------------------------------------------------------------

import os

import adscompat
import paths

#: compat_snapshot 结果缓存，键 = (normcase 安装目录, 目录 mtime)。
#: 为什么缓存：每次构建系统提示词都扫注册表 + 读 buildInfo.xml 太浪费，
#: 进程内安装环境不会随回合变化；为什么带 mtime：安装升级/卸载后
#: 目录 mtime 变化即自动重探，不需要重启后端。
_COMPAT_SNAPSHOT_CACHE: dict[tuple[str, float], dict] = {}


def _compat_install_candidates(cfg: dict) -> list:
    """按可信度从高到低列出候选 ADS 安装目录。

    优先级与后端其它安装判定一致：cfg 显式指定 > 环境变量 HPEESOF_DIR
    （官方启动 ADS 时必设，最能代表"当前正在运行的这个安装"）>
    install_state 里登记过的安装（有官方年份证据者优先，其次目录较新者）。
    """
    out = []
    for key in ("ads_dir", "hpeesof_dir"):
        raw = cfg.get(key)
        if isinstance(raw, str) and raw.strip():
            out.append(os.path.normpath(raw.strip()))
    env_dir = os.environ.get(paths.ENV_ADS_DIR, "")
    if env_dir.strip():
        out.append(os.path.normpath(env_dir.strip()))
    ranked = []
    for entry in paths.ads_installs().values():
        ads_dir = str(entry.get("ads_dir") or "").strip()
        if not ads_dir:
            continue
        year = entry.get("year")
        try:
            mtime = os.path.getmtime(ads_dir)
        except OSError:
            mtime = 0.0
        ranked.append((1 if isinstance(year, int) and year > 0 else 0, mtime, ads_dir))
    ranked.sort(reverse=True)
    out.extend(d for _, _, d in ranked)
    return out


def compat_snapshot(cfg: dict) -> dict:
    """当前 ADS 环境的兼容性快照，供 agent._system_prompt 消费。

    返回 ``{"available": bool, "ads_version": {year, status, update, build},
    "capabilities": {"qt_binding": {status, reason, binding}, ...}}``；
    字段名与 agent.py 消费逻辑严格对齐（snap["available"]、
    ads_version.year/status/update/build、capabilities.qt_binding.reason/
    status），任何一侧改动必须两侧同步。

    为什么整体吞异常：这只是提示词附注的依据，探测失败（无 ADS、注册表
    不可读等）绝不能让对话中断 —— 任何异常一律返回 ``{"available": False}``，
    agent 侧自然跳过附注。
    """
    try:
        ads_dir = ""
        for cand in _compat_install_candidates(cfg or {}):
            if cand and os.path.isdir(cand):
                ads_dir = cand
                break
        if not ads_dir:
            return {"available": False}
        key = (os.path.normcase(ads_dir), os.path.getmtime(ads_dir))
        cached = _COMPAT_SNAPSHOT_CACHE.get(key)
        if cached is not None:
            return dict(cached)

        detect = adscompat.detect_version(ads_dir)
        profile = detect.get("profile")
        if not isinstance(profile, dict):
            profile = adscompat.profile_for(detect.get("year")) or {}
        year = detect.get("year")
        binding_name = profile.get("qt_binding")
        if detect.get("status") == "known" and isinstance(year, int):
            # 为什么带 verified/experimental 后缀：同一句「官方确认 PySide6」
            # 在实机基线年份与纯文档年份上可信度不同，提示词要能区分。
            evidence = ("实机回归基线" if profile.get("status") == "verified"
                        else "官方文档证据，未实机验证")
            reason = f"ADS {year} {evidence}：Qt 绑定 {binding_name or '?'}"
        else:
            reason = "无法确认 ADS 版本，Qt 绑定未知"
        snap = {
            "available": True,
            "install_dir": ads_dir,
            "detect_source": detect.get("source") or "",
            "ads_version": {
                "year": year if isinstance(year, int) else None,
                "status": detect.get("status") or "unknown",
                "update": detect.get("update") or "",
                "build": detect.get("build") or "",
            },
            "capabilities": {
                "qt_binding": {
                    "status": profile.get("status") or "unknown",
                    "reason": reason,
                    "binding": binding_name or None,
                },
                "python_console": profile.get("python_console") or "unknown",
                "automation_api": profile.get("automation_api") or "unknown",
                "addon_contract": profile.get("addon_contract") or "unverified",
            },
        }
        _COMPAT_SNAPSHOT_CACHE[key] = snap
        return dict(snap)
    except Exception:  # noqa: BLE001 — 探测失败绝不上抛（见 docstring）
        return {"available": False}
