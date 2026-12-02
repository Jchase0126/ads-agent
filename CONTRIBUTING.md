# 开发说明

本项目源码公开，尚未选择开源许可证。公开可见性不代表额外复制或再分发授权。

## 开发环境

- Windows、Python 3.12 或 ADS 2027 自带 Python。
- 离线测试依赖：UI 测试需要 PySide6（实际运行使用 ADS 自带组件）；`numpy` / `scipy`
  （计算子进程、器件模型拟合）与 `pymupdf`（PDF 手册真实样本）缺了会让相关用例跳过，
  而测试骨架把"有跳过的文件"判为失败。
- 需要 ADS 2027 自带解释器的个别用例在没有 ADS 的机器上只能跳过；只有托管 CI
  （GitHub runner）用 `ADS_AGENT_TEST_EXPECT_SKIP=ads` 显式放行，本机默认仍判失败。
- ADS 数据库、建图和仿真验收需要已授权的 ADS 2027。

```powershell
python -m pip install PySide6==6.8.3 numpy scipy pymupdf
python tests/run_tests.py
python tools/build_release.py
```

不要提交 API 密钥、config.ini、会话、日志、仿真数据或 dist 产物。
新增运行模块时同步更新 release_manifest.py。
使用功能分支和 Pull Request 合入 master，避免把未完成修改混入版本发布。

完整发布步骤见 [版本迭代与发布](docs/releases/版本迭代与发布.md)。
