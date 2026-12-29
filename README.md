# AI DevFlow V1.0

面向个人开发者与小型研发团队的本地 AI 开发编排器（Windows 11 优先）。通过确定性控制器协调官方编码客户端（Codex / Antigravity）完成开发、独立评审、S0 整改、检查点登记与中断恢复，用户始终保留风险审批与最终发布决定权。

## 当前进度

| 里程碑 | 状态 | 说明 |
| --- | --- | --- |
| P0 双客户端接入验证 | ✅ 已通过（2026-12-29） | 独立实测报告与脱敏证据见 [docs/P0/](docs/P0/) |
| P1 调度内核 | ✅ 已通过（2026-12-29） | 无界面核心、SQLite 存储、契约、Mock 适配器、评审整改与 56 项测试，见 [docs/P1/](docs/P1/) |
| P2 双客户端与 Git | ✅ 已通过（2026-12-29） | Codex/Antigravity 官方适配器、Git 树指纹与检查点守卫、接入 P1 控制器的真实双端联调与评审整改（68 项测试），见 [docs/P2/](docs/P2/) |
| P3～P7 | ⏳ 待启动 | 连续阶段与计划导入、秘书简报、Web 面板、故障注入与最终验收 |

## 快速开始（P1 无界面核心）

仅依赖 Python 3.11+ 标准库（已在 Python 3.12.3 验证）：

```powershell
# 1. 运行完整单元测试
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -v

# 2. 运行 P1 演示场景（S0 整改闭环 / 并发峰值 / 中断恢复 / 计费与额度故障）
python -m devflow demo --scenario all

# 3. 使用 CLI 操作本地 SQLite 数据库
python -m devflow --db .devflow/devflow.db init --max-concurrency 2
python -m devflow --db .devflow/devflow.db status
```

## 文档导航

- [需求书](docs/01-AI-DevFlow-V1.0-需求书.md)
- [开发计划书](docs/02-AI-DevFlow-V1.0-开发计划书.md)
- [P0 双客户端接入验证报告](docs/P0/P0-双客户端接入验证报告.md)
- [P1 架构说明与状态转换表](docs/P1/architecture.md)
- [P1 接口与数据契约](docs/P1/contracts.md)
- [P1 任务清单](docs/P1/task-checklist.md)
- [P1 测试方案](docs/P1/test-plan.md)
- [P1 调度内核验证报告](docs/P1/P1-调度内核验证报告.md)
- [AGENTS.md](AGENTS.md)
