# ADS Agent 文档导航

按用途划分为以下 5 个子目录：

## 1. 用户指南（`guides/`）
- [安装说明](guides/安装说明.md) — 安装、多版本共存、可选 `rftools-mcp` 配置与卸载
- [工作区创建与打开](guides/工作区创建与打开.md) — 对话式新建/查找/切换工作区说明与失败码对照
- [数据手册建模说明](guides/数据手册建模说明.md) — PDF 上传解析、参数证据门禁与器件模型库流程

## 2. 建图、仿真与设计规范（`rules/`）
- [原理图建图与射频仿真规范](rules/原理图建图与射频仿真规范.md) — 对话建图与正交走线规范、SPICE 导入与射频设计硬约束、模型仿真调用规则及 `audit_rf` Layout 审查边界
- [原理图建图规则手册](rules/原理图建图规则手册.md) — 由 `schematic_rules.py` 自动生成的阶段流水线与规则总表

## 3. 技术规范与接口契约（`specs/`）
- [优化回路接口契约](specs/优化回路接口契约.md) — `run_optimization` 参数空间、GP 代理与训练点表契约
- [数据展示窗口生成接口契约](specs/数据展示窗口生成接口契约.md) — `build_data_display` 与 DDS 模板注册表契约
- [原厂模型原生列表说明](specs/原厂模型原生列表说明.md) — 原厂 Design Kit Palette 机制与 `/models/open_native_list` 接口
- [上下文用量规范](specs/context-usage-spec.md) — Token 统计、缓存/推理归一化与面板用量展示契约
- [RF 计算器与对拍清单](specs/RF计算器与对拍清单.md) — 29 页 RF 计算器公式与 AppCAD 数值对拍清单
- [AI 驱动射频设计规划（2026-11-17）](specs/规划_对标Keysight_AI驱动射频设计_2026-11-17.md) — 对标 Keysight AI 射频设计的架构演进规划

## 4. 兼容性与版本证据（`compat/`）
- [兼容性矩阵](compat/兼容性矩阵.md) — Windows / ADS 2024–2027 逐功能支持矩阵与验收清单
- [版本证据报告](compat/版本证据报告.md) — ADS 2022–2027 版本探测、Python/Qt 绑定与 API 实测证据

## 5. 版本迭代与发布（`releases/`）
- [版本迭代与发布](releases/版本迭代与发布.md) — 版本号更新、打包自检与 GitHub Actions 自动发布流程
- `1.0.1.md` – `1.3.6.md` — 历史版本 Release Notes（由 `.github/workflows/release.yml` 自动引用）
