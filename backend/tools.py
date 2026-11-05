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
                "变量/控制器排位、端口朝向全部自动。给任何实例写了坐标则按 explicit "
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
                               "description": "auto = 按信号流自动布局（推荐；instances 全部"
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
LOCAL_TOOLS = {"publish_design_result", "run_design_optimization",
               "validate_device_model"} \
    | set(datasheet_models.HANDLERS) | set(datasheet_curves.HANDLERS) \
    | set(device_models.HANDLERS)

# 独立计算工具（2026-10-30）：NumPy/SciPy 优化、拟合、大规模搜索/数据处理
# 在后端的计算子进程里执行，绝不进入 ADS GUI 主线程（run_python 是主线程
# 同步 exec，真实日志里 2976 次 minimize / 78.6 秒的脚本就是这么卡死界面的，
# 见 docs/ADS未响应审查与优化方案_2026-10-30.md）。run_compute 由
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
            "传入数据，把最终结果赋给变量 result（或调用 emit_result(obj)）。"
            "任何预计超过几秒钟的计算必须用本工具而不是 run_python——"
            "run_python 在 ADS 主线程同步执行，长计算会把整个界面卡死。"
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
                                   "不会带进计算进程，需要的数据必须显式放进这里",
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
# 契约：docs/数据展示窗口生成_接口契约_2026-11-05.md §1 / §2 / §12。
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
