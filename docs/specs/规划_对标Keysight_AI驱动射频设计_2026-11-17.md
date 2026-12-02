# 项目规划：对标 Keysight《AI-Driven RF Design: From Scripts to Autonomous Agents》

- 日期：2026-11-17
- 依据材料：Keysight 官方博客（2026-09-09 发布，"射频学堂"译文整理）+ 2026-11-17 本项目全量复审结论（三代理并行审查 + 全量离线测试 106/107 + 实机验收档案）
- 本文档作用：把文章提出的要求逐条转成可执行条目，对照项目现状给出差距分析与分波次规划；作为 1.4.0 之后到 L4 轨道启动前的主规划
- 关联文档：[优化回路接口契约](优化回路接口契约.md)、[CHANGELOG](../../CHANGELOG.md)

---

## 1. 文章提出的要求（逐条提炼）

以下 13 条是原文与译文明确提出的工程要求，按主题分组。每条标注：项目现状判定（✅ 已达成 / ◐ 部分达成 / ❌ 缺失）。

### R1 分级演进纪律：L0→L5，不许跳级

原文把 AI 进入射频设计流程划成六级：

| 等级 | 名称 | 核心特征 |
| --- | --- | --- |
| L0 | 手工 | 工程师 GUI 点选、扫参数、凭经验判读 |
| L1 | 自动化 | Python/TCL 脚本固化重复任务 |
| L2 | 副驾驶与代理模型 | AI 帮查文档、配分析；代理模型快速逼近物理 |
| L3 | 领域智能体 | 自然语言下达目标与约束，智能体自主编排"跑求解器→看结果→调参数"，工程师变策略导演 |
| L4 | 智能体之智能体 | 原理图/版图/EM/热/封装多智能体协同，关键验证节点人工介入 |
| L5 | 组织级智能 | 全生命周期自主、可治理可验证、沉淀机构知识 |

核心纪律：**先在 L2 证明可靠性，再把自主权交给 L4 以上智能体**。跳级要出事。

### R2 领域智能体（L3）的判据

- 工程师用自然语言下达目标与约束（不是下操作指令）；
- 智能体自主编排一串任务：跑求解器、看结果、调参数；
- 人从"操作员"转为"策略导演"。

### R3 六类支撑技术

ANN/DNN（非线性行为建模）、CNN（几何/走线→EM 响应）、LLM/LRM/LAM（智能体=加领域训练的 LAM）、强化学习（感知-行动范式）、进化/遗传算法（多目标折中）、GP 高斯过程（小样本、预测带置信区间）。

### R4 代理模型五步法（DOE 流程）

1. 定义与器件相关的参数空间；2. DOE 算法挑稀疏网格点；3. 全波求解器只仿真这些点；4. 训练 ANN 或 GP 代理；5. 包络内平滑准确插值。
收益基准：与 EM 仿真误差 1%~3%，最快 1000 倍加速，可调滤波器面积省 30%。

### R5 代理模型红线：不外推

代理模型被训练数据分布严格约束，**不能安全外推**。优化器把参数推出训练包络，精度迅速崩掉；模型表现依赖设计空间内足够且有代表性的数据。代理是"在已知空间替你省时间"，不是"替你探索未知"。

### R6 GP 置信度触发昂贵求解

让模型自己判断"我有多不确定"：GP 给出置信区间，优化器跑到没把握的区域自动回全波求解器算真值再更新模型——既不浪费算力，也不在没数据的地方胡猜。

### R7 优化：从"好初值"到自主搜索

传统优化靠工程师直觉给初值再沿坡下山，初值不好就掉局部最优。用贝叶斯优化、强化学习在高维空间自主搜索，不把胜负押在第一猜。

### R8 知识固化框架：capture–accelerate–orchestrate

- Capture 捕获：把人的意图数字化——资深工程师"没被记录的鼠标点击"写成脚本、可执行流程；杂乱实测数据清洗对齐结构化；
- Accelerate 加速：标准化数据进 ML 训练回路出代理模型；
- Orchestrate 编排：模型回灌 EDA，程序化编排复杂工作流，组织里谁都能跑。

原文判断：AI 模型的上限取决于训练它的数据和流程逻辑；结构化知识沉淀是"敢信任自主智能体"的前提。

### R9 脚本 / 技能 / 智能体三层区分

Script=刚性确定性代码序列，不理解意图；Skill=接受模糊/自然语言指令执行一小块活，可调多个脚本；Agent=构建在 LAM/LRM/LLM 上，会拆解目标、动态选技能、以新方式串联。

### R10 验证协议（"谁来刹车"）

- 不加约束的生成式 AI 会幻觉，必须执行严格验证协议，把模型钉在真实物理约束上（例：EM 代理必须满足无源性）；
- 多智能体整体结果交叉验证：AI 提的原理图送回高保真真值求解器复算；
- 工艺约束类校验（DRC、LVS）**硬编码进流水线，不能交给模型自觉**；
- 人依然关键：定初始边界条件 + 风险/预算/外部承诺节点最终签核。

### R11 风险缓解总纲

AI 只用来做快速预优化和初始化、大幅收窄设计空间；**最终验证与签核一律回到传统 EDA 求解器**。分阶段走，不跳级。

### R12 L5 前的五道坎及防线

数据稀缺（高频工艺数据少且专有）、强非线性建模（宽带记忆效应/变温谐波）、缺乏可解释性（讲不出为什么成立就不敢信）、代理模型漂移（不用实测持续再校准，优化的就是失真近似）、集成难题（遗留数据库/专有 PDK/多求解器统一成 AI 可读体系）。

### R13 ADS 2027 代理式 AI 方向（2026-10-06 发布）

MCP 服务器把智能体接进 ADS；工作流录成宏供智能体学习；图形化设计转智能体可读代码；Keysight 仿真验证智能体输出。配套产品积木：EDA Tool Assistant（CoPilot）、EDA Learning Assistant、ADS 原生 ANN 元件、BYOM。

---

## 2. 逐条对标分析（现状 / 证据 / 差距）

### R1 分级纪律 → ◐（L3 主体达成，可靠性证明尚有缺口）

- 现状：L3 主链已实机验收（隔离工程 E:\ADS\Work\ads_agent_acc，ADS 2027，T1-T9 全绿，见实机验收文档）。L2 证据链完备：GP 代理 + EI/UCB 置信选点 + 退化降级 + out_of_envelope 硬标记。
- 差距：按 R1"先证明可靠性再谈自主"的标准，当前属"演示级 L3"而非"产线级 L3"——2026-11-17 复审发现 2 个 P0、8 个 P1（见 §3），其中并发互斥（P0-2）与孤儿作业（P1-5）正是"自主权之下完整性失守"的典型问题。
- 行动：W1 波次收口，全部清零后 L3 才能按文章标准宣布闭环。

### R2 领域智能体判据 → ✅（达成，一处断点）

- 现状：自然语言目标/约束 → run_optimization 冻结 spec → 编排器自主"改参→仿真→读数→确定性评估→选点"循环，与 R2 定义逐字对齐；预算/取消/等待语义完整。
- 断点：模型侧闭环有一处断——_summarize_tool_result 把 best_point/points_tail/progress 折叠成"（dict，已省略）"（backend/agent.py:489-505），智能体"看结果调参数"在模型侧拿不到数，靠再发读数调用补救。属 P1-7，W1 修。

### R3 六类支撑技术 → ◐（2/6：GP、LLM/LAM）

- 已有：GP（backend/gp_surrogate.py，ARD-RBF、log10 空间、EI/UCB，纯 numpy）；LLM+工具派发即 LAM 形态（backend/agent.py + backend/tools.py）。
- 缺：ANN/DNN 代理、CNN 布局→EM 响应、强化学习、进化/遗传算法。其中进化算法对应真实需求（见 R7/W3），ANN 可借 ADS 原生 ANN 元件（R13）后置，CNN/RL 属 L4+ 弹药，暂缓。

### R4 代理模型五步法 → ✅（口径更保守，收益形态不同）

- 逐条对上：①spec 定义参数空间（含 log 维）；②历史点<8 自动降级 sweep/random（即 DOE 起步）；③每个点都过真实仿真 + 三账闸门；④GP 训练；⑤包络内插值 + out_of_envelope 硬标记 + _clip 夹回。
- 差异要明示：本项目代理**只用于选点，不用于跳过仿真**——赚的是样本效率（更少仿真次数），不是文章的 1000x 单次评估加速。这是诚实性红线（代理值≠仿真值）换来的取舍，符合 R11 总纲，是差异化强项不是落后；"自己的 1000x 叙事"=W2 的跨作业继承量化指标。

### R5 不外推红线 → ✅

- out_of_envelope 硬标记贯穿（backend/opt_orchestrator.py:628-643、962-965），GP 候选越界被 _clip 夹回但如实保留标记；GP 产物（均值/采集值）绝不进 job.points 与结论。
- 待办（小）：契约 §1.5 与 agent.py 实际改动回写同步（复审 P2-10）。

### R6 置信度触发昂贵求解 → ✅（等价实现）

- 文章语义是"不确定处才算真值"；本项目每个候选点都算真值（更保守），EI/UCB 用 GP 方差主动向不确定区域探索（backend/gp_surrogate.py），std=inf 退化为近似随机探索。语义等价且更强。

### R7 自主搜索 → ◐（贝叶斯有，多目标无）

- 已有：bayes 策略（GP+EI/UCB），不依赖好初值；sweep/random 兜底与降级链。
- 缺：多目标帕累托。当前 spec 目标为加权和单目标，文章点名的"PA 效率 vs 功耗、滤波器体积 vs 选择性、LNA 增益 vs 噪声系数"类折中表达不了；进化策略（NSGA-II 类）未实现。→ W3。

### R8 capture–accelerate–orchestrate → ◐（Capture 强，Accelerate 刚起步）

- Capture ✅ 最厚：PDF→有源器件模型页级证据链、原理图建图规则手册（自动生成+行号刷新）、layout golden 基线、验收证据 sha256 归档、器件模型库（身份/发布/检索/导入/放置）。
- Accelerate ◐：训练点表 v1 已资产化（data/opt_points/<工作区>/<cell>.jsonl，原子追加），但跨作业继承有两处阻塞：P1-2 语义 bug（见下）+ 无陈旧度/设计版本标记（R12 漂移防线缺失）。
- Orchestrate ✅：结构化作业 + 验收三件套（ads_probe / acceptance_workspace / acceptance_opt）+ MCP bridge 双向探索。
- P1-2 详述：backend/opt_train_table.py:31-37 docstring 与契约 §1.1 声明"入库的是策略空间值（log 维为 10^x 变换前）"，而编排器实际写入自然值（backend/opt_orchestrator.py:698-700、846-850）。v1 运行时无恙（GP 用内存行自行 _strategy_coords 变换），但契约承诺的 query_points 跨作业继承会把 log 维自然值直接喂 GP，与 log10 bounds 错一个数量级变换。修复方向：**以自然值为准**（数据已是自然值，无需迁移），改 docstring + 契约 §1.1 + load_history_matrix 在喂 GP 前补 _strategy_coords 变换。

### R9 脚本/技能/智能体三层 → ✅（结构天然对齐）

ads_ops.py 确定性函数=Script；backend/tools.py 登记 schema 的工具=Skill（一个工具内部编排多个 ads_ops 调用）；agent.py 的 LLM 派发=Agent。mcp_bridge 把外部技能（rftools 三件、drawio）挂上技能架。无需改造，作为术语基准即可。

### R10 验证协议 → ✅（超出文章要求，本项目最强项）

- 物理约束钉死：design_metrics 确定性评估、指标边界、结构指纹逐点核对（design_changed 六终止之一）；
- 交叉验证：结论必须作业内新鲜仿真复核（SIMULATION_CALL_RULES optimization 纪律条）；结果复用走含值指纹 + staleness；
- DRC 类硬编码：netlist_check、wire geometry gate、布局门禁全部外置于 LLM（闸门在流水线，不在模型自觉）——与 R10 原文"必须硬编码"逐字一致；
- 人签核：对话式发起/取消/force 确认，wait_timeout 如实标"不得当作完整结论"。
- 待收紧（W1）：SPICE 不完整门禁集合漏 run_optimization（backend/agent.py:2246-2248，P1-6）——验证协议自身有个洞。

### R11 风险缓解总纲 → ✅

每个候选点真仿真、代理值不进结论、partial 语义、失败率>0.5 止损、违约点照常入库供避让。本项目就是按这条总纲建的。

### R12 五道坎 → 逐条：

- 数据稀缺 ◐：器件库+训练表在补；高频工艺数据天然受限，靠持续积累；
- 强非线性 ❌ 未涉及（S 参数/偏置类线性与小信号为主，行为级 PA 建模不在范围）；
- 可解释性 ◐：provenance 三账+证据链好于行业平均；选点理由叙述弱（stop_detail 有收敛语，逐点"为什么选这"无叙事）→ W3 顺带；
- 代理漂移 ❌ 无防线：训练表无设计版本/时间戳陈旧度标记，无实测再校准入口 → W2 补标记，实测校准留待有测量数据后；
- 集成 ✅ 强项：插件驻留 ADS、HTTP 工具服务、MCP bridge、验收探针。

### R13 ADS 2027 官方代理能力 → ◐（方向在轨，姿态是反向）

- 现状：mcp_bridge（backend/mcp_bridge.py）是"自 backend 连外部 MCP server"（vendor/rftools-mcp），与官方"ADS 侧提供 MCP server 供外部智能体接入"互为镜像；
- 机会：①把自家工具面（run_optimization 提交/轮询、build_schematic、读数）暴露成 MCP server，外部编排器（Claude 等任意 MCP 客户端）即可当"策略导演"——这是通往 L4 的最短路径；②探测/评估接入官方 ADS MCP（tools/ads_probe.py 可扩就绪探针项）；
- 障碍（W0 决策）：vendor/rftools-mcp 未进发布白名单（release_manifest.py:53 登记了 mcp_bridge.py 却不含 vendor），发布版三个 rftools 工具在用户机必然失败。

---

## 3. 遗留工程债：L3 收口清单（2026-11-17 复审结论）

按"必须修（P0）/应修（P1）/建议（P2 精选）"分级，全部为未提交代码上的问题。

### P0（发布阻塞）

1. 验收哈希口径错配：docs/实机验收_优化回路_2026-11-14.md:131 的 spec_sha256 现场重算命令对 spec 全量哈希，而 backend/optimization_job.py:104-111 计算前剔除 frozen_at/spec_sha256——按文档重算必不一致，T4 按红线判废。改文档命令（剔除两键）即可。
2. 并发作业同设计无互斥：backend/tools.py:2236 handler 无并发门槛 + ThreadingHTTPServer 多轮并发 + 执行步 set_design_variables→run_simulation 非原子（backend/opt_orchestrator.py:715-741），作业交叉改参污染且结构指纹不含 VAR 值、事后不可检出。需 per-(workspace,library,cell) 互斥或"同设计同时只允许一个作业"的显式拒绝。

### P1（合入前应修）

1. ctx.save() 落盘失败静默（backend/opt_orchestrator.py:594-599），终态可 ok=true 而盘上文件停在 running；
2. 训练表 params 语义与 docstring/契约相反（详见 §2 R8，修复方案已定：以自然值为准）；
3. verify_spec 零生产调用（backend/optimization_job.py:193-202），run_opt_job 入口应接通；顺带统一 weight 校验口径（tools 允许 0 vs job 要求正数，backend/tools.py:2143-2145 与 optimization_job.py:163-166）；
4. GP 子进程 wait 超时不 cancel（backend/opt_orchestrator.py:937-947），连续超时占满 compute 池致 GP 永久降级；
5. wait_timeout 孤儿作业：backend/tools.py:2303-2310 只 break，Turn 注销后（backend/agent.py:2794）cancel 链断，后台仍逐点改参仿真，污染下一轮；取消回执也不含 optimization（backend/agent.py:1669-1670）；
6. SPICE 门禁漏 run_optimization（backend/agent.py:2246-2248）；
7. 模型侧摘要折叠 best_point/points_tail（backend/agent.py:489-505）；
8. 新旧优化纪律冲突：新章节强制 run_optimization vs 第 22 条仍教 run_design_optimization 手动循环（backend/agent.py:1133-1138 与 1255-1264），模型会随机路由到绕开全部闸门的旧路径。

### 测试与工具

- test_ads_probe 红（106/107）：tests/test_ads_probe.py:409 子场景漏注 tasklist_run 走了真 tasklist；tools/ads_probe.py:186 subprocess.run 无 errors 参数，PYTHONUTF8=1 环境下 GBK 输出炸 reader 线程；且机器上开着 ADS 时该用例必挂。修：补假注入 + errors="replace"。

### 仓库卫生（提交前收口）

- _mcp_rev/（AGPL drawio 克隆 + 嵌套 .git，与 vendor 内容 md5 重复）与 artifacts/（38MB，含 32MB cherry_studio 第三方反编译产物）都不在 .gitignore，remote 是 GitHub，一次 git add -A 即永久污染；
- vendor/rftools-mcp 打包决策（见 R13）；THIRD-PARTY-NOTICES 补 rftools-mcp（MIT）条目；
- artifacts 二选一：小体积证据选择性入库（剔除 cherry_studio/__pycache__/本机 cfg）或整体 ignore + 文档标注"本机证据"——**需用户拍板**。

---

## 4. 波次规划

排序原则：R1 纪律——先把 L3 的可靠性证明补完（W0/W1），再做 Accelerate 能力（W2），然后扩搜索表达力（W3），最后开 L4 轨道（W4）。每波给验收标准，沿用本项目"离线测试 + 实机验收单 + 证据归档"三件套文化。

### W0 即时收口（预计半天）

| 项 | 内容 |
| --- | --- |
| 0.1 | P0-1：验收文档哈希重算命令修正（剔除 frozen_at/spec_sha256 两键） |
| 0.2 | test_ads_probe 修复：409 行补 tasklist_run 假注入；ads_probe.py:186 加 errors="replace" |
| 0.3 | .gitignore 收口：_mcp_rev/、artifacts/（按用户决策）、artifacts 内 cfg 副本 |
| 0.4 | 需用户拍板：artifacts 入库口径；vendor 进发布白名单 vs 发布版摘除 rftools 工具 |

验收：全量 107 套件绿 + PYTHONUTF8=1 环境重跑 test_ads_probe 绿 + git add -n 干跑确认无 38MB 误入。

### W1 L3 收口（P0-2 + P1 全清，预计 2-3 天）

| 项 | 内容 | 对应文章要求 |
| --- | --- | --- |
| 1.1 | per-(workspace,library,cell) 作业互斥，冲突时返回明确 reason | R1 可靠性前提 |
| 1.2 | ctx.save() 失败升级为终态 failed/stopped + 摘要 ok 联动 | R10 |
| 1.3 | verify_spec 接入 run_opt_job 入口 + weight 口径统一 | R10 |
| 1.4 | GP wait 超时补 compute.cancel；compute_manager 终态记录回收（P2-6 顺带） | R10 |
| 1.5 | 孤儿作业：wait_timeout 时置 orch_cancel 或登记可取消句柄；propagate_cancel 补 optimization 回执 | R10 人签核链 |
| 1.6 | schematic_mutations 补 run_optimization | R10 |
| 1.7 | _summarize_tool_result 为 run_optimization 增加特判（best_point/points_tail/progress 进模型侧，参照 run_compute 先例） | R2 闭环 |
| 1.8 | SYSTEM_PROMPT 第 22 条改写：新旧工具适用域划分（设计任务 job_id vs 裸参数空间），明确禁止手动逐点循环 | R2 |
| 1.9 | P2 顺带：_evaluate_one 空 results 防护；cancelled 固定文案；register_job 对账 id | R10 |

验收：新增离线用例（并发互斥、save 失败、cancel 回执、摘要保真）+ 全量回归绿 + 实机小规模复跑 T7（取消）与一次并发冲突场景，证据归档。

### W2 Accelerate 闭环（训练表→跨作业加速，预计 3-5 天）

| 项 | 内容 | 对应文章要求 |
| --- | --- | --- |
| 2.1 | 训练表语义统一：docstring/契约 §1.1 改为自然值口径；load_history_matrix 喂 GP 前补 _strategy_coords 变换；失败点入库的 docstring 说法按实际行为修正 | R4/R8 |
| 2.2 | 跨作业继承：新作业 warm start——同 cell 历史点（结构指纹口径过滤）预填 GP，bayes 从第一天就有先验 | R4/R7 |
| 2.3 | 漂移防线：训练表行加 design_version/结构指纹/时间戳，查询侧陈旧度标记（对齐 _reuse_recent_simulation 的既有 staleness 做法） | R12 |
| 2.4 | 量化验收：同 cell 第二次优化仿真次数对比首次下降幅度（先以 bayes-24 基线测对照，阈值实测后写入验收单）；诚实性不变——继承点只影响选点，不省略复核仿真 | R11 |

验收：离线（语义一致性、变换正确性、陈旧度过滤）+ 实机同 cell 两连跑证据（继承前后 sim 次数、最优值一致性）。

### W3 多目标与搜索表达力（预计 1-2 周）

| 项 | 内容 | 对应文章要求 |
| --- | --- | --- |
| 3.1 | spec 扩展：objectives 支持多目标，新增 pareto 策略（纯 numpy NSGA-II 简化版：非支配排序+拥挤度，或 ε-Pareto 存档；GP 代理仍可用于批量预筛） | R3 进化算法 / R7 |
| 3.2 | 前沿输出：job 摘要新增 pareto_front（点+指标向量），DDS 数据展示窗口加帕累托散点渲染 | R2 |
| 3.3 | 可解释性顺带：每选点附一句策略侧理由（EI 值/距离前沿/探索 vs 利用），进 points_tail | R12 |
| 3.4 | 验收：离线基准（双目标解析用例）+ 实机双目标案例（如增益 vs 静态电流） | — |

### W4 MCP 对外与 L4 轨道（预计 1-2 周，可与 W3 并行启动评估）

| 项 | 内容 | 对应文章要求 |
| --- | --- | --- |
| 4.1 | 决策并执行 vendor 打包方案（W0.4 的延续） | R13 |
| 4.2 | 自家 MCP server：把 run_optimization 提交/轮询/取消、build_schematic、read_traces 摘要面暴露为 stdio MCP server，外部任意 MCP 客户端可当策略导演 | R13 |
| 4.3 | 官方 ADS MCP 探测：ads_probe 增加官方 MCP 就绪探针项，评估与自家工具面的职责划分 | R13 |
| 4.4 | L4 雏形（远期）：原理图/布局/EM 技能分包为子智能体，中央编排器拆解子任务——以 4.2 的 MCP 面为底座渐进演化，不另起炉灶 | R1 L4 |

验收：外部 MCP 客户端（任一主流）完成"提交作业→轮询→取 best_point"全链演示 + 证据归档。

---

## 5. 明确暂缓清单（防止范围蔓延）

| 项 | 理由 |
| --- | --- |
| ANN/DNN 代理、CNN 布局→EM 预测 | GP 已覆盖当前样本量级；ANN 可待 ADS 原生 ANN 元件路径（R13）成熟后评估，避免自训模型的数据/维护负担 |
| 强化学习搜索 | 贝叶斯在当前预算规模（≤14400s、几十点）内更优；RL 需要交互量远超现有作业规模 |
| 实测数据再校准（硬件在环） | 依赖测量数据来源，当前无实测进回路的通道；W2.3 的陈旧度标记先立框架 |
| 强非线性行为建模（宽带记忆 PA 等） | 超出当前 S 参数/小信号主线，等具体设计任务牵引 |
| 从零生成网表/拓扑发现（扩散模型类） | 文章定位为前沿研究方向，与本项目"确定性闸门"文化冲突面大，观察 |

---

## 6. 风险与依赖

1. W1.1 互斥语义要谨慎：拒绝新作业 vs 排队等待，涉及用户体验，建议"显式拒绝 + reason + 提示已有作业 id"，不做隐式排队（排队会放大 wait_timeout 问题）；
2. W2.2 继承点若含旧设计版本数据，结构指纹过滤是硬前提，否则重蹈"代理漂移"（R12）——2.3 必须先于或同步于 2.2；
3. W4.2 暴露 MCP 面意味着信任边界外移（外部客户端可提交作业），需复用既有全部闸门（spec 冻结、预算上限、互斥、取消）并补鉴权口径，不可旁路；
4. 全程遵守 R11：任何加速手段（继承、代理预筛）只作用于选点，最终结论永远由作业内新鲜仿真复核。

---

——完——
