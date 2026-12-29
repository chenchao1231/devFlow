# P1 测试方案

## 1. 测试分层与覆盖矩阵

| 测试文件 | 对应验收项 | 验证要点 |
| --- | --- | --- |
| `tests/test_config_and_redaction.py` | 基础契约 | 并发上限默认 1 且拒绝 ≤ 0/非整数；脱敏隐藏 API Key / Bearer Token / 密码 / 私钥片段 |
| `tests/test_schema_validation.py` | A4 | 缺字段、额外字段、错误版本、短提交号、无效枚举、伪完成均被拒；正确评审/开发 JSON 通过 |
| `tests/test_db_and_evidence.py` | 数据完整性 | SQLite 迁移幂等、所有核心表存在、唯一约束阻止重复写入、EvidenceStore SHA-256 校验与损坏检测 |
| `tests/test_controller_flow.py` | A2, A4 | 正常闭环（首次开发 → S0 整改 → 复验关闭 → 通过，计 1 次整改）；S1/S2 有条件通过且重复上报不重复建单/首次发现轮次不变；整改上限与连续两次无实质进展暂停；重复事件去重；错配证据/旧提交/未运行必需测试均阻止放行 |
| `tests/test_billing_and_quota.py` | A5 | 对首次派发、重试、会话续接分别注入 `billing_source=unknown`、`overage_risk=True`、`quota_status=exhausted`、`quota_status=unknown`，断言**模型调用次数 = 0**且保留暂停原因与恢复记录；共享额度恢复后 `auto` 项目仅入队一次（含重复恢复通知），`manual` 项目保持等待人工继续；用户主动暂停/停止不被额度恢复重启 |
| `tests/test_concurrency_and_lock.py` | A6 | 3 个独立项目同时入队，验证上限 1 峰值 = 1、上限 2 峰值 = 2；同一项目串行；同一工作区通过不同路径别名（大小写/相对路径/尾斜杠）登记为 2 个项目，提高并发上限至 2 也不并发写入 |
| `tests/test_recovery_and_anomalies.py` | A4, A5 | 评审结果落盘后、判定前模拟中断并重启，恢复后幂等写入判定，不重复计数、不重复派发下阶段；非法 JSON、超时、以及 P0 实测复现的“被拒的必要步骤 + SUCCESS 退出码 0”与“错误字段层级”均被拦截并暂停；取消请求与终止确认分别记录 |
| `tests/test_cli_and_demo.py` | 交付演示 | CLI 初始化/入队/调度/状态/暂停/继续/恢复通知，以及 `demo --scenario all` 全流程可重复运行 |

## 2. 执行命令

```powershell
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -v
```
