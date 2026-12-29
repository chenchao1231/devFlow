# P1 调度内核架构说明

## 1. 模块边界

| 模块 | 文件 | 职责 | 禁止行为 |
| --- | --- | --- | --- |
| Config | `src/devflow/config.py` | 加载与校验全局并发上限（正整数，默认 1）、整改上限（默认 3）、目录与策略配置 | 不读取凭证正文 |
| Models | `src/devflow/models.py` | 阶段状态、步骤状态、运行状态、问题严重度、错误类别与数据类 | 不包含 I/O 副作用 |
| Redaction | `src/devflow/redaction.py` | 脱敏日志与导出中的 API Key、Bearer Token、密码及凭证路径字段 | 不保留原始秘密值 |
| Schema | `src/devflow/schema.py` | 版本化 JSON Schema 与严格校验器（支持开发与评审结果契约） | 不接受缺失字段、额外字段或非匹配版本 |
| DB | `src/devflow/db.py` | SQLite WAL 模式、事务化锁控制、版本化迁移及唯一性约束 | 不绕过外键/唯一约束 |
| Evidence Store | `src/devflow/evidence.py` | 落盘脱敏日志与结果快照，计算 SHA-256 校验和，维护索引与归属校验 | 不写入未脱敏原始秘密 |
| Adapter Contract | `src/devflow/adapter.py` | 定义 `check_available` / `check_auth` / `get_capabilities` / `start` / `resume` / `stream_events` / `cancel` / `collect_result` 契约 | 未知能力不得按已支持处理 |
| Mock Adapter | `src/devflow/mock_adapter.py` | P1 模拟适配器：S0 整改、非法 JSON、超时、重复事件、被拒必需步骤与 SUCCESS 并存、错误字段层级、计费/额度故障与并发延时 | 不发起真实模型或网络调用 |
| Workspace Guard | `src/devflow/workspace.py` | 规范化路径（消除大小写、斜杠、相对路径及 symlink/junction 别名）与写锁检查 | 不允许同工作区并发写入 |
| Controller | `src/devflow/controller.py` | 跨项目队列调度、计费守卫、意图日志、质量门槛判定、幂等恢复、额度恢复策略与审批记录 | 不信任自然语言“完成”或模型 `verdict` |
| CLI & Demo | `src/devflow/cli.py`, `src/devflow/demo.py` | 无界面命令行入口与可重复演示 | 不直接改写数据库放行状态 |

## 2. 阶段状态转换表

| 当前状态 | 触发条件 | 目标状态 | 记录的步骤 (`current_step`) | 动作与备注 |
| --- | --- | --- | --- | --- |
| `PENDING` | 前置依赖满足且调度获得名额 + 计费校验通过 | `DEVELOPING` | `DISPATCH_INTENT` → `DISPATCHED` | 创建运行记录与输入快照，派发开发任务 |
| `PENDING` | 依赖未满足 | `PENDING` | `WAITING_DEPENDENCY` | 保持排队，不占名额 |
| `DEVELOPING` | 开发完成且结构化结果、终止信号、工作区校验通过 | `REVIEWING` | `CANDIDATE_CREATED` | 登记候选检查点，运行必需测试，等待派发评审 |
| `DEVELOPING` | 计费异常/额度耗尽 | `PAUSED` | `WAITING_QUOTA` | 零模型调用，保留受限角色与暂停原因 |
| `DEVELOPING` | 授权失败/超限/非法输出/被拒必需操作/超时 | `PAUSED` | `ANOMALY_PAUSED` | 保留现场与原因，不推进 |
| `REVIEWING` | 评审存在异常（格式/归属/终止/授权/被拒必需操作） | `PAUSED` | `ANOMALY_PAUSED` | 忽略 `verdict` 建议 |
| `REVIEWING` | 已确认 S0 未关闭，且未达整改上限、未连续两次无实质进展 | `REMEDIATING` | `REMEDIATION_QUEUED` | 计数 +1，生成限定整改任务，重新排队 |
| `REVIEWING` | 已确认 S0 未关闭，达到整改上限或同一 S0 连续两次无实质进展 | `PAUSED` | `REMEDIATION_EXHAUSTED` | 展示历次差异与复验记录，等待用户决策 |
| `REVIEWING` | 无 S0，但核心条件未满足、必需测试未运行或证据不足 | `PAUSED` | `EVIDENCE_GAP` | 列出具体缺口 |
| `REVIEWING` | 核心满足、必需测试通过、无未关闭 S0，仅余 S1/S2 | `CONDITIONAL_PASSED` | `VERDICT_COMMITTED` | 登记遗留项，允许后续阶段解锁 |
| `REVIEWING` | 核心满足、必需测试通过、无未关闭 S0 且无遗留问题 | `PASSED` | `VERDICT_COMMITTED` | 允许后续阶段解锁 |
| `REMEDIATING` | 整改完成并生成新候选 | `REVIEWING` | `CANDIDATE_CREATED` | 保留原问题记录，进入新一轮复审 |
| `PASSED` / `CONDITIONAL_PASSED` | 所有阶段放行 | `FINAL_REVIEW` | `AWAITING_FINAL_REVIEW` | 等待最终集成验收 |
| `FINAL_REVIEW` | 最终条件满足 | `READY_FOR_RELEASE` | `READY_FOR_RELEASE` | 仅提示可交由用户决定，不自动合并/推送 |
| 任意活跃状态 | 用户主动暂停 | `PAUSED` | `USER_PAUSED` | 标记 `pause_source = 'user'`，额度恢复不得自动重启 |
| 任意活跃状态 | 用户主动停止 | `PAUSED` | `USER_STOPPED` | 记录取消请求与终止确认，标记 `pause_source = 'user'` |
| 任意暂停状态 | 额度恢复通知 | 视项目策略 | `auto`: 重新入队；`manual`: 保持 `PAUSED` 等待人工继续 | 仅当 `pause_source == 'quota'` 生效；重复通知幂等 |
| 任意非终态 | 缺少硬依赖/授权失效 | `BLOCKED` | `BLOCKED` | 记录原因，等待依赖/授权恢复 |
| 任意运行 | 不可恢复执行失败 | `FAILED` | `FAILED` | 释放名额，保留工作区写保护 |

## 3. 质量门槛判定顺序

严格按《需求书》第 4 节顺序执行：

1. **异常拦截**：授权、工作区、终止信号、输出格式、字段层级、必要操作被拒、候选身份异常 → `PAUSED`。
2. **S0 止损**：存在已确认未关闭 S0，且已达整改上限（默认 3）或同一 S0 连续 2 次无实质进展 → `PAUSED`。
3. **S0 整改**：存在已确认未关闭 S0，仍可整改 → `REMEDIATING`。
4. **证据缺口**：无明确 S0，但核心验收未满足、必需测试未通过/未运行、或证据 ID 缺失/越界/旧候选 → `PAUSED`。
5. **有条件通过**：核心条件满足、必需测试通过、无未关闭 S0，仅余 S1/S2 → `CONDITIONAL_PASSED`。
6. **通过**：全部条件满足且无遗留问题 → `PASSED`。

## 4. 中断恢复矩阵

控制器在每一步采用「记录意图 → 执行外部动作 → 写入可核验结果」三段式：

| 中断时点 | 恢复前核对 | 允许的下一步 |
| --- | --- | --- |
| `DISPATCH_INTENT`（启动结果未知） | 原运行记录、进程状态、输出目录与工作区 | 仅确认未启动时重新派发；否则保持 `PAUSED` |
| 代码已改动，尚无候选 | 原进程、预期基准、修改来源与范围 | 保留现场，`PAUSED` 等待核实 |
| Git/候选生成成功，DB 未登记 | 分支、父提交、运行关联和内容 | 唯一匹配才补登记，禁止重复提交 |
| `CANDIDATE_CREATED`（候选已登记，评审未派发） | 候选身份与评审派发记录 | 复用既有候选，仅派发评审 |
| `RESULT_PERSISTED`（结果已落盘，判定未写入） | 结果契约、轮次、证据归属、既有结论 | 幂等写入判定，不重复计数、不重复启动下阶段 |

## 5. 并发、名额与写锁事务

`dispatch_next()` 在 SQLite `BEGIN IMMEDIATE` 事务内原子完成：
1. 统计全局活跃任务数（`runs.status IN ('starting', 'running', 'unknown')`），若 `>= max_concurrency` 则停止派发。
2. 按队列顺序筛选 `queue_items.status = 'queued'` 的任务：
   - 检查项目是否已有活跃任务（同项目串行）。
   - 检查规范化 `workspace_key` 是否被其他项目或未完成运行锁定（工作区别名防并发写）。
   - 确认通过后将队列项置为 `dispatched`，登记运行意图与写锁。
3. 排队任务不占名额；进程确认结束后释放名额；未完成的工作区写保护持续保留直至检查点或人工解除。
