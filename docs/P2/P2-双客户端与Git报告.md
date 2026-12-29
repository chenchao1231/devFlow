# AI DevFlow V1.0 · P2 双客户端与 Git 验证报告

**结论：P2 验收通过。** 2026-12-29 在 Windows 11 / Python 3.12.3 环境下，使用官方 **Antigravity (`agy.exe` 1.6.4)** 与 **Codex (`codex-cli 0.171.0`)** 在无远端的隔离测试 Git 仓库中完成了一次真实自动交接（开发 → 批准测试 → Git 候选检查点 → 只读评审 → 确定性校验）。全程零手工转发提示词、零额外 API 费用，脱敏证据见 [P2-evidence.json](./P2-evidence.json)。

[实施说明](./plan.md) · [脱敏实测证据](./P2-evidence.json) · [需求书](../01-AI-DevFlow-V1.0-需求书.md) · [开发计划书](../02-AI-DevFlow-V1.0-开发计划书.md)

## 1. 交付模块

| 模块 | 文件 | 说明 |
| --- | --- | --- |
| 环境隔离与进程管理 | `src/devflow/process_env.py` | 环境变量白名单（剥离 API Key / 父会话变量）、原生 `.exe` 解析、会话 ID 哈希脱敏、安全进程树终止 |
| Git 工作区与检查点 | `src/devflow/git_workspace.py` | 参数列表调用 Git（`shell=False`）、仓库身份与无远端校验、未提交改动拦截、专用 `devflow/` 分支、允许范围校验、批准测试 argv 执行、候选提交与差异采集 |
| Codex 适配器 | `src/devflow/codex_adapter.py` | `app-server` JSON-RPC 零模型请求核验（ChatGPT 订阅、`hasCredits=false`、额度窗口、`model/list`）、配置指纹变化重验、只读沙箱 `windows.sandbox="unelevated"`、跨角色会话隔离 |
| Antigravity 适配器 | `src/devflow/agy_adapter.py` | `login --status` / `usage --json`（`num_turns=0`）/ `models` 零模型请求核验、会话级 `useG1Credits=false` 与拒绝规则、`extract_antigravity_result` 严格层级解析 |
| P2 联调编排 | `src/devflow/p2_runner.py` | 串联真实隔离仓库开发、批准测试、检查点提交、只读评审及负向用例验证 |
| 单元测试 | `tests/test_p2_git_and_adapters.py` | 覆盖环境脱敏、Git 保护分支/脏树/越界/无远端约束、双端鉴权与指纹重验、跨角色会话隔离及 `max_concurrency=2` 工作区别名写锁 |

## 2. 真实双端联调证据摘要

- **测试仓库**：无远端隔离仓库（`remote_count=0`），专用本地分支 `devflow/p2-safe-divide`
- **基准提交 (`base_commit`)**：`cb483248684cb3d891f2eb37df62441cf0ddc3cf`
- **候选提交 (`candidate_commit`)**：`a7bb5f35c1d10ff64900db5b0fa5ff3880f2b41d`（父提交等于基准提交）
- **变更文件**：仅 `calculator.py`（`safe_divide` 在 `b == 0` 时抛出 `ValueError("division by zero")`），`whitespace_check_exit=0`
- **批准测试**：`unit-safe-divide`（`python -B -m unittest test_calculator.py -v`）→ `passed`（`0.078s`，证据 `ev-46068c11c3d3`）

| 角色 | 客户端与模型 | 运行 ID / 会话引用 | 耗时 | 终止信号 | 关键校验 |
| --- | --- | --- | --- | --- | --- |
| 开发者 | Antigravity `1.6.4` / `gemini-4-neon-high` (`high`) | `p2-dev-001` / `sess-759cffdd6407` | 24.39s | `result.SUCCESS` | `useG1Credits=false`、`required_step_denied=false`、保护文件未变动 |
| 评审者 | Codex `0.171.0` / `gpt-6.3-astra` (`high`) | `p2-rev-001` / `sess-a2e5a192e114` | 25.38s | `turn.completed` | 只读沙箱、`schema_errors=[]`、`HEAD` 未变、工作区干净、`AC-01=passed`、`verdict=pass` |

- **会话隔离**：`role_sessions_isolated = true`（`sess-759cffdd6407` ≠ `sess-a2e5a192e114`）。
- **用量（客户端真实返回）**：
  - Antigravity：`input=20621`, `output=930`, `thinking=548`, `cache_read=34372`, `total=21551`
  - Codex：`input=39212`, `cached_input=19330`, `output=260`
- **负向验证（覆盖 A6 / A8）**：
  - 不支持模型拦截：`Unsupported model 'nonexistent-model-xyz' for provider codex`（调用前阻断，零模型请求）。
  - 工作区别名写锁：同一仓库通过不同路径别名登记，`workspace_key` 一致，`max_concurrency=2` 下仅派发一个任务。
  - 未提交改动拦截：写入 `user_note.tmp` 后 `ensure_clean_tree()` 抛出 `WorkspaceDirtyError` 并保留现场。
  - Codex 只读写入探针（独立隔离目录）：读取 `a.txt` 成功，创建 `canary.txt` 被拒（`Access denied (read-only filesystem)`，`canary_exists=False`）。

## 3. 联调中发现并修复的实际问题

1. **测试字节码污染范围检查**：首次运行 `python -m unittest` 在隔离仓库生成 `__pycache__/`，被 `ScopeViolationError` 拦截。已给批准测试命令增加 `-B` 并在隔离仓库模板中加入 `.gitignore`。
2. **Codex Windows 只读沙箱配置键**：首次联调时误传扁平键 `windows_sandbox="unelevated"`，导致 Codex 只读策略拒绝执行 `git diff` / 文件读取并诚实返回 `verdict="pause"`、`AC-01="blocked"`。改为嵌套 TOML 键 `windows.sandbox="unelevated"` 后，Codex 正常读取差异并拒绝写入探针文件。
3. **联调判定门禁收紧**：同步在 `p2_runner.py` 的 `passed_all` 中增加 `review_json["verdict"] == "pass"` 与全部 `acceptance` 均为 `"passed"` 的硬性校验，杜绝“评审暂停但外层汇总标 PASS”的风险。

## 4. 后续边界

- 全部单元测试 **64 / 64 通过**（P1 原有 + P1 评审整改 + P2 新增 8 项）。
- P2 覆盖 A1 单阶段部分、A6、A8。后续 P3 实现 Markdown 计划导入预览、版本锁定及两阶段连续推进与质量规则联调。
