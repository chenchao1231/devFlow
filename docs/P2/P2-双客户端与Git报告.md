# AI DevFlow V1.0 · P2 双客户端与 Git 验证报告

**结论：P2 经独立代码评审整改复测通过。** 2026-12-29 针对基于提交 `7d13abe` 的评审所提出的 **9 项 S0 与 2 项 S1** 全部完成整改，将 `p2_runner.py` 完整接入 P1 `DevFlowController` 调度与质量门槛，并通过全部 68 项仓库单元测试、评审方 19 项定向回归脚本以及一次全程由控制器驱动的真实隔离双客户端联调。脱敏证据见 [P2-evidence.json](./P2-evidence.json)。

[实施说明](./plan.md) · [脱敏实测证据](./P2-evidence.json) · [需求书](../01-AI-DevFlow-V1.0-需求书.md) · [开发计划书](../02-AI-DevFlow-V1.0-开发计划书.md)

## 1. 评审整改汇总（基于 `7d13abe`）

| 编号 | 整改要点 | 复测结果 |
| --- | --- | --- |
| S0-01 | `p2_runner.py` 移除直调适配器旁路，改由 `_VerifiedDevAdapter` + `_PromptedReviewerAdapter` 接入 `DevFlowController.enqueue_stage()` / `run_until_idle()`；最终结论完全读取控制器持久化状态与记录 | ✅ `stage=PASSED`, `runs=2`, `reviews=1`, `test_records=1`, 开发期 `workspace_locks` 持有 |
| S0-02 | 全部评审判定交由 P1 控制器执行（空验收清单、未关闭 S0、错误上下文/轮次、`required_step_denied=True` 均无法放行） | ✅ 4 项回归全部通过 |
| S0-03 | `_VerifiedDevAdapter` 在开发结果非 `completed`/失败/被拒时不提交候选；正常完成后由程序从 Git 与批准测试采集真实 `candidate_commit`、`changed_files`、`tests_run`，组装严格 Schema v1 开发结果交由控制器校验 | ✅ 2 项回归全部通过 |
| S0-04 | 每次派发前经控制器实时调用 `check_auth()`；`AgyAdapter` 要求 `login --status` 显式确认 OAuth；`CodexAdapter` 检查全部额度窗口（含 `primary`/`secondary`/`rateLimitsByLimitId`） | ✅ 开发期评审额度耗尽时 Codex 调用次数为 0；未知登录/次窗口耗尽均阻断 |
| S0-05 | `AgyAdapter.stream_events()` 按官方嵌套结构解包 `init.init` 与 `step_update.step_update.tool_info.error.type`，正确识别被拒的必要工具操作 | ✅ 通过 |
| S0-06 | `GitWorkspace` 新增基于临时 `GIT_INDEX_FILE` 的 `snapshot_tree_id()` 与 `commit_tree_id()`；批准测试前后及提交前后严格校验同一不可变 Tree ID | ✅ 测试后修改文件被拒且未提交 |
| S0-07 | `create_or_switch_branch()` 切换前强制检查工作区干净；`commit_checkpoint()` 校验 `expected_parent_sha` 防止意外中间提交漂移 | ✅ 2 项回归全部通过 |
| S0-08 | 临时隔离仓库仍按次销毁，但 SQLite 与证据文件保存在持久化目录（本地 `.devflow/p2-latest/`），`run_token`/运行 ID 唯一，导出 JSON 脱敏本地绝对路径（`repo_ref`） | ✅ 返回后证据文件存在且 SHA-256 可校验 |
| S0-09 | `CodexAdapter._probe_app_server()` 使用后台读取线程 + `queue.Queue.get(timeout=...)` 严格执行超时并立即终止进程；双适配器均在独立线程并发排空 `stderr` | ✅ 静默进程 0.2s 超时立即返回 |
| S1-01 | `AdapterCapabilities` 新增 `model_reasoning_efforts` 逐模型校验强度组合；`CodexAdapter` / `AgyAdapter` 与控制器联动拒绝不支持的模型+档位组合 | ✅ 通过 |
| S1-02 | `GitWorkspace.dirty_files()` / `diff_from()` 改用 `-z` NUL 分隔输出并正确解析 UTF-8 中文路径及重命名两端 | ✅ `结果.txt` 精确还原 |

## 2. 真实双端联调证据（控制器驱动）

- **运行标识**：`run_token=p2-20261229T065104Z-2d07985c`，隔离仓库 `remote_count=0`，专用本地分支 `devflow/p2-safe-divide`
- **提交与树指纹**：
  - `base_commit`: `c8ef60d3a742b5c9f1987a7b73268b987604c588`
  - `candidate_commit`: `f63c35071b96ae7f697bb432c82e5653d90b6448`（父提交 = 基准提交）
  - `tested_tree_id`: `808f9fec609c3ebe674bc3d2153294002aa1508a`（测试前、测试后、暂存区与最终提交树一致）
- **开发者运行**：Antigravity `1.6.4` (`gemini-4-neon-high`, `high`) — `run-93f1420ec760` / `sess-b2ab095170c8` / `result.SUCCESS` / 证据 `ev-78ae527a8307` / 保护文件未变
- **批准测试**：`unit-safe-divide`（`python -B -m unittest test_calculator.py -v`）→ `passed`（绑定 `ev-78ae527a8307`）
- **评审者运行**：Codex `0.171.0` (`gpt-6.3-astra`, `high`, 只读沙箱) — `run-3be8ad518784` / `sess-f27dee6c9037` / `turn.completed` / 证据 `ev-00b141065688` / `HEAD` 未变 / 工作区干净 / `AC-01=passed` / `verdict=pass`
- **控制器最终判定**：`controller_stage_status = PASSED`，`controller_current_step = VERDICT_COMMITTED`，`controller_decision = PASSED`，`role_sessions_isolated = true`
- **负向验证**：不支持模型调用前阻断、工作区别名同锁键、脏目录 `user_note.tmp` 拦截均通过。

## 3. 复测命令与结果

- `python -B -m unittest discover -s tests -v`：**68 / 68 通过**（含新增 `tests/test_p2_review_regressions.py`）
- `python -B review_p2_7d13abe.py`（评审方 19 项定向回归脚本）：**19 / 19 通过（32.639s）**
- 持久化证据校验：重开 `.devflow/p2-latest/p2.db`，`ev-78ae527a8307` 与 `ev-00b141065688` 存在且 `verify() == True`。
