# P2 双客户端与 Git 实施说明

## 1. 目标与边界

按 P0 实测通过的订阅方式接入官方 **Antigravity (`agy.exe`)** 与 **Codex (`codex.exe`)**，在无远端的隔离测试 Git 仓库中完成一次真实双端自动交接（零手工转发提示词），覆盖 A1 单阶段部分、A6（只读与工作区别名写锁）和 A8（不支持模型拦截与配置变更重验）。

## 2. 模块设计

| 模块 | 文件 | 职责 |
| --- | --- | --- |
| Process Env | `src/devflow/process_env.py` | 环境变量白名单（剥离 API Key 与父会话变量）、定位原生 `.exe`、安全进程树终止 |
| Git Workspace | `src/devflow/git_workspace.py` | 校验仓库身份与无远端约束、检测未提交改动、专用本地分支、范围检查、批准的测试执行（argv 列表，`shell=False`）、候选提交与差异采集 |
| Codex Adapter | `src/devflow/codex_adapter.py` | 通过 `app-server` JSON-RPC 零模型请求核验订阅身份、额度与模型清单；通过 `codex exec --json --output-schema` 只读评审，隔离会话与错误分类 |
| Antigravity Adapter | `src/devflow/agy_adapter.py` | 通过 `agy login --status`、`agy usage --json`（`num_turns=0`）与 `agy models` 零模型请求核验；会话级 `useG1Credits=false` 与工具拒绝规则 |
| P2 Runner | `src/devflow/p2_runner.py` | 串联隔离测试仓库、Antigravity 开发 → 批准测试 → Git 候选检查点 → Codex 只读评审 → 确定性控制器判定，并执行负向验证场景 |

## 3. 安全硬约束

1. **零额外费用**：每次派发、重试、续接前均实时核验账号/订阅/额度/超额风险，配置指纹（账号、模型、推理档位、CLI 版本、只读约束）变化自动重验。
2. **无 Shell 拼接**：所有外部进程（`git`、`codex`、`agy`、批准测试）一律以参数列表 + `shell=False` 启动，拒绝模型提供的任意命令。
3. **会话隔离**：开发者与评审者会话 ID 按 `(project_id, stage_id, role)` 隔离，禁止跨角色复用。
4. **脱敏证据**：不记录凭证正文、邮箱全文、原始账户响应或真实会话 ID 原文（仅存短哈希引用）。
