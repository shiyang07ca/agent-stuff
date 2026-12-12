# 编排模式：使用与排障

用 `/orchestrate` 开启，`/orchestrate status` 查看当前模型、角色和工具限制，`/orchestrate off` 恢复原设置。无需加载额外技能。模型定义见 [model-roles.ts](../extensions/shared/model-roles.ts)，任务选择和验收规则由 [orchestrate.ts](../extensions/orchestrate.ts) 在模式开启时注入。

## 选择入口

| 场景 | 操作 |
| --- | --- |
| 已掌握上下文的局部低风险改动 | 主会话直接完成和验收。 |
| 广泛调查调用方或大量运行记录 | `delegate_investigation` 交回事实、风险、未知、变更与验证，不能边查边修。 |
| 可独立验收的一步实现 | `delegate_implementation` 提供 `objective`、`files`、`verification`。例如目标是“取消后不再启动新任务”，列出允许修改的实现和测试，并要求验证取消与正常完成两条路径。 |
| 同一实现返工 | `continue_implementation` 传最近一次的 `run_id` 及增量 `requirements`，包括外部改动和新决定。不是 child session ID。 |
| 高风险改动或用户明确要求审查 | `review_work` 使用干净上下文，`kind: change` 审查改动，`kind: decision` 咨询高风险抉择或两次无进展的前提。普通会话也可以调用。 |

新子会话不继承主聊天历史，依据信任设置加载项目说明和技能。子任务不再委派，临时服务交回前停止。需要跨回合保留的服务由主会话管理。

## 验收

进程正常退出、实现报告 `STATUS: completed` 和主会话验收是三件事。报告缺少有效状态时为 `unconfirmed`。核对实际 diff、命令退出码、产物与副作用，检查未验证项及待定决策。`Worktree: unchanged` 与完成声明不符时查明原因；`unknown` 不表示工作树干净。`inspect_worktree` 接受字面路径，未跟踪文件另用 `read`。

独立审查返回 `ship`、`fix-first` 或 `rethink`；咨询返回 `proceed`、`gather-info` 或 `rethink`。缺少有效结论不是通过。修复后只在引入新风险或仍不确定时再审。

## 恢复与排障

- 运行目录以工具返回的 `State` 为准。先查 `state.json` 的 `stopConfirmed`，再看已有的 `result.json`、`activity.json`、子会话和工作树。未启动 reporter 时可能没有会话记录；五分钟没有完成工具只是一条提示。
- 停止未确认时不要启动替代写任务。关闭编排或切换模型不能解除活动任务的写保护。重载时会核对进程身份和 tmux pane；进程停止未确认与界面清理警告不同。保护仅覆盖本会话，不是跨终端锁或权限沙箱。
- 仅当前父会话已确认停止的实现任务可续接。复用原历史、目录、profile 与模型，使用当前工具策略并创建新运行。历史丢失、模型不可用或身份不符时不自动换模型。独立任务、推翻方案或需要换模型时重新委派。普通 `subagent` 不支持此续接。
- 支持的规划模型之间切换保留模式；切到不支持的模型会退出编排。模式使用 `context_with_system` 注入请求，不写入历史。若其他扩展在 `before_agent_start` 覆盖整个系统提示，需先排查提示冲突。
