# AI DevFlow V1.0 · P2 双客户端与 Git 验证报告

**结论：P2 经三轮独立代码评审整改复测通过。** 2026-12-29 先后完成首轮 9 项 S0 + 2 项 S1（`a77d81e`）、复审 R01～R07（`2e469dc`）及第三轮剩余 4 项 S0 + 1 项 S1 加固。仓库 **70/70** 单元测试、首轮 **19/19**、第二轮 **10/10** 及第三轮 **10/10**（共 **109** 项测试）全部通过，且最新真实联调 SQLite / SHA-256 / Git Tree ID 已独立核验一致。脱敏证据见 [P2-evidence.json](./P2-evidence.json)。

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

## 2. 复审整改汇总（R01～R07，基于 `0010bb4`）

| 编号 | 整改要点 | 复测结果 |
| --- | --- | --- |
| R01 | `_VerifiedDevAdapter` 在执行测试和规范化之前严格校验原始开发输出（`schema_version`、`stage_id`、`status`、`summary` 与声明文件集合 = 实际 Git 差异），并单独导出 `raw_developer_report` | ✅ 错误阶段/版本/文件均拒绝且不提交 |
| R02 | `_VerifiedDevAdapter.cancel()` 维护运行级取消状态并在测试前后及提交前三重核查；测试/收尾期间停止诚实返回 `termination_confirmed=False`，杜绝孤立 Git 提交 | ✅ 停止后 `HEAD == base` 且 `candidates=0` |
| R03 | 即使复用指定 `store_dir`，每次运行仍创建独立 `run_token` 子目录并写入 `latest.json` 指针，不覆盖历史记录 | ✅ 连续两次复用 `store_dir` 均通过 |
| R04 | `CodexAdapter` 追踪 `command_execution` 成功/失败/拒绝次数；若评审所有尝试读取均失败，标记 `required_step_denied=True` 与 `REQUIRED_STEP_DENIED` | ✅ 通过 |
| R05 | `AgyAdapter` 与 `CodexAdapter` 对已声明但缺少有效数值的额度窗口统一返回 `quota_status="unknown"` | ✅ 两端均阻断 |
| R06 | `DevFlowController._check_dispatch_eligibility()` 调整为先执行 `check_auth()` 刷新账号能力快照，再调用 `get_capabilities()` 核验模型与档位 | ✅ 当轮即拦截被移除模型 |
| R07 | `GitWorkspace.commit_checkpoint()` 按 `git status -z` 仅暂存存在未暂存/未跟踪改动的文件，保留已暂存重命名/删除（如 `git mv app.py 模块.py`） | ✅ 提交树与测试树完全一致 |

## 3. 真实双端联调证据（控制器驱动）

- **运行标识**：`run_token=p2-20261229T070921Z-3ea70962`，持久化目录 `.devflow/p2-runs/p2-20261229T070921Z-3ea70962/`（`latest.json` 指针已写入），隔离仓库 `remote_count=0`，专用本地分支 `devflow/p2-safe-divide`
- **提交与树指纹**：
  - `base_commit`: `84d1a64e87cb2c717af90d45786a4b3c5f665230`
  - `candidate_commit`: `25b230e6d37aec864df88f44c9ecbf5c6795fa61`（父提交 = 基准提交）
  - `tested_tree_id`: `808f9fec609c3ebe674bc3d2153294002aa1508a`（与前轮重放树完全一致）
- **开发者运行**：Antigravity `1.6.4` (`gemini-4-neon-high`, `high`) — `run-3ff62d5c8c34` / `ev-4853ce5ac400` / `raw_developer_report` 已独立保存
- **评审者运行**：Codex `0.171.0` (`gpt-6.3-astra`, `high`, 只读沙箱) — `run-66d57215e5a8` / `ev-514e959921b0` / `controller_decision=PASSED` / `role_sessions_isolated=true`
- **控制器最终判定**：`controller_stage_status = PASSED`，`controller_current_step = VERDICT_COMMITTED`

## 4. 第三轮评审加固汇总（基于 `98c511f`）

| 编号 | 加固要点 | 复测结果 |
| --- | --- | --- |
| R01 | `_VerifiedDevAdapter.collect_result()` 在测试/提交前严格校验 `raw.run_id == req.run_id`；兼容 P1 格式分支调用完整 `validate_dev_result()` | ✅ 错误 `run_id` 与非法 SHA/类型均拦截且 `HEAD` 未变 |
| R02 | `GitWorkspace.commit_checkpoint()` 增加 `should_cancel` 回调，在 `git write-tree` 核验后、`git commit` 前执行最终取消检查 | ✅ 写出树后停止不再产生孤立提交（`head_changed=False`, `candidates=0`） |
| R04 | `CodexAdapter` 追踪针对目标候选的成功 `git diff`/`git show` 检查并记录脱敏命令文本；仅执行无关命令或零读取均标 `REQUIRED_STEP_DENIED` | ✅ 混合失败/零读取均 `PAUSED`，有效读取 `PASSED` |
| R05 | `AgyAdapter` 校验 `remaining_fraction` 有限且位于 `[0, 1]`；`CodexAdapter` 校验 `usedPercent` 有限且 `>= 0` | ✅ `1.25` 与 `-1` 均返回 `unknown` |
| R06 | `AgyAdapter.check_auth()` 在账号或 CLI 版本变化时清理 `_cached_caps`，触发当轮重新执行 `agy models` | ✅ 切换账号后立即拦截被移除模型 |

## 5. 复测命令与结果

- `python -B -m unittest discover -s tests -v`：**70 / 70 通过**（含永久化的 `test_round3_regressions`）
- `python -B review_p2_7d13abe.py`：**19 / 19 通过**
- `python -B recheck_0010bb4.py`：**10 / 10 通过**
- `python -B recheck_98c511f.py`：**10 / 10 通过**
