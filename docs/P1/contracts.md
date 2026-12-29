# P1 接口与数据契约

## 1. 适配器契约（`src/devflow/adapter.py`）

| 方法 | 输入 | 输出 | 约束 |
| --- | --- | --- | --- |
| `check_available()` | 无 | `AvailabilityResult` | 返回安装状态、版本、原因；无法确定返回 `unknown` |
| `check_auth(role_config)` | 角色配置 | `AuthCheckResult` | 返回 `auth_status`、`billing_source`、`overage_risk`、`quota_status` 及脱敏依据；禁止读取凭证正文 |
| `get_capabilities()` | 无 | `AdapterCapabilities` | 声明支持模型、推理档位、结构化输出、终止事件、会话续接、取消、权限边界与探测依据 |
| `start(request)` | `RunRequest` | `RunHandle` | 绑定运行 ID、角色快照、授权目录、任务与结果契约 |
| `resume(request, session_id)` | `RunRequest`, 会话 ID | `RunHandle` | 先复核角色、权限、计费与额度；不支持续接时抛出异常或返回不可用 |
| `stream_events(handle)` | `RunHandle` | `Iterator[AgentEvent]` | 归一化开始、进度、工具结果、拒绝、完成、失败，保留顺序与脱敏引用 |
| `cancel(handle)` | `RunHandle` | `CancelResult` | 返回取消请求与终止确认 |
| `collect_result(handle)` | `RunHandle` | `AgentResult` | 汇总退出码、终止事件、最终结构化 JSON、会话 ID 与可用 token 用量 |

### 计费与额度守卫契约

每次 `start`、`retry`、`resume` 派发前均调用 `check_auth` 并判定：
- `billing_source` 必须为 `"subscription"`，否则阻断并暂停（`BILLING_SOURCE_UNKNOWN`）。
- `overage_risk` 必须为 `False`（零额外费用），否则阻断并暂停（`OVERAGE_PAYMENT_REQUIRED`）。
- `quota_status` 必须为 `"available"`；为 `"exhausted"` 时阻断并暂停（`QUOTA_EXHAUSTED`）；为 `"unknown"` 时阻断并暂停（`QUOTA_UNKNOWN`）。
- 以上任一条件未通过时，适配器模型调用计数必须保持为 `0`。

### P1 执行结果与恢复

- 开发结果的 `produced_commit`、`changed_files` 和 `tests_run` 由执行层提供。控制器比对模型声明，缺失执行记录时不使用模型自报值补齐。必需测试必须关联生成候选的开发运行、通过记录与完整的结果文件。
- 新发现的 S0 不能直接进入已接受或已关闭状态。同一轮的同一问题 ID 若报告彼此冲突，暂停该次评审。更换证据编号、行号及增减其他缺陷均不重置持续未解决的 S0 计数。
- 派发前重新核对占位记录和工作区。调用前已确认失败时释放名额。启动后执行结果未知时保留写锁和名额，禁止自动重放。恢复时若结果文件缺失、损坏或归属不匹配，暂停核实。
- 以上规则收紧了已有字段的核验逻辑，开发和评审 JSON 结构仍为 v1。SQLite 的迁移版本为 v2。

## 2. 评审结果契约（Schema Version 1）

```json
{
  "schema_version": 1,
  "stage_id": "P2",
  "candidate_commit": "0123456789abcdef0123456789abcdef01234567",
  "review_round": 2,
  "acceptance": [
    {"id": "AC-01", "status": "passed", "evidence": "test-17"}
  ],
  "issues": [
    {
      "id": "P2-001",
      "severity": "S1",
      "status": "open",
      "file": "src/export.py",
      "line": 42,
      "impact": "空结果缺少提示",
      "evidence": "case-08",
      "fix": "为零条记录显示明确提示"
    }
  ],
  "verdict": "conditional_pass"
}
```

校验规则（`src/devflow/schema.py`）：
- 顶层禁止缺失或额外字段（`additionalProperties: false`）。
- `schema_version` 必须为整数 `1`。
- `stage_id` 非空字符串；`candidate_commit` 为完整 40 位十六进制提交号；`review_round` 为正整数。
- `acceptance` 每项必须包含 `id`、`status`（`passed` / `failed` / `blocked` / `not_run`）、`evidence`。
- `issues` 每项必须包含 `id`、`severity`（`S0` / `S1` / `S2`）、`status`（`open` / `reverified_closed` / `reopened` / `accepted_risk`）、`file`、`line`（正整数）、`impact`、`evidence`、`fix`。
- `verdict` 必须为 `pass` / `conditional_pass` / `remediate` / `pause` 之一；但控制器**绝不**单凭 `verdict` 放行。
- 严格区分字段层级：例如 Antigravity P0 实测的 `event=result` → `result.status` 与 `result.structured_output`，拒绝误读顶层字段。

## 3. SQLite 核心表与唯一性约束

- `schema_migrations`：`version` 主键
- `settings`：`key` 主键（如 `max_concurrency`, `max_remediation_rounds`）
- `projects`：`project_id` 主键，含 `workspace_raw`, `workspace_key`（规范化路径）, `quota_recovery_policy`（默认 `auto`）
- `plan_versions`：`UNIQUE(project_id, version)`
- `stages`：`UNIQUE(project_id, plan_version, stage_id)`，记录 `status`, `current_step`, `remediation_count`, `review_round`, `pause_source`, `pause_reason`, `pause_epoch`, `restricted_role`
- `role_configs`：`PRIMARY KEY(project_id, role)`（持久化尚未运行过的角色配置，保证首次恢复即可派发下游/评审）
- `role_snapshots`：不可变角色配置快照
- `runs`：`run_id` 主键，`UNIQUE(idempotency_key)`
- `queue_items`：`queue_id` 主键，`UNIQUE(dedupe_key)`（保证重复恢复通知只入队一次；额度恢复键含 `pause_epoch`）
- `workspace_locks`：`workspace_key` 主键（保证跨别名物理互斥）
- `candidates`：`UNIQUE(project_id, stage_id, commit_sha)`，含 `parent_sha`, `base_sha`
- `test_records`：`UNIQUE(project_id, candidate_commit, test_id)`
- `reviews`：`UNIQUE(project_id, stage_id, candidate_commit, review_round)`（仅存正式质量门槛判定，防止同轮重复写入结论）
- `review_attempts`：`run_id` 主键（记录异常/格式错误/超时等评审尝试，避免占用合法重试轮次）
- `issues` & `issue_history`：保留稳定 ID、首次发现轮次与历次证据变更
- `events`：`UNIQUE(run_id, event_seq)` 及 `UNIQUE(project_id, dedupe_key)`（去重重复事件）
- `evidence_files`：保存落盘相对路径、类型与 `sha256` 校验和
- `approvals`：绑定具体动作与目标对象的审批记录
- `reports`：后续 P4 使用
- `quota_notifications`：记录额度恢复通知与处理结果（幂等去重）
