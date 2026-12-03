# ACP Runtime 改造设计

状态：提案 / Phase 0；基线 main c346f7d。本文不表示 TRAE 本机兼容性已验证。

## 1. 目标与非目标

最终所有 Skill Task 使用 TRAE ACP v1（stdio JSON-RPC），验收后移除 Exec/Resume；不接入其他 Agent 或模型 API。不改变 Workflow JSON、单 Worker、SQLite、工作区、产物、独立 Approval 的语义。不把 ACP plan/tool call 当作 Workflow Task 或 Skill Phase。现有 interactive 字段仅表示是否允许业务多轮交互。

## 2. 模块及接口

Web -> Store/Scheduler -> Worker -> AgentAdapter -> Trae ACP Client -> traecli acp serve。

- trae.py：厂商启动参数、环境变量、SKILL.md 绝对路径、目录上下文和权限策略。
- acp_client.py：SDK 连接、initialize、new/load、prompt、cancel、关闭及进程树清理。
- acp_events.py：按当前 session/turn 归集文本、规范化事件，stderr 独立收集；不保存思考内容。
- interaction.py：仅业务结果校验，删除 CLI help 探测、resume 参数选择和私有 session 事件解析。
- Worker/Store：保留 task/attempt/approval/产物语义；适配 ACP 返回结果、持久化 session、turn、protocol、active_seconds。
- event_cli.py：保留业务子步骤与产物上报；ACP 不自动识别 Skill 业务阶段。

使用官方 Python SDK，Phase 0 不改变主项目依赖，验证通过后锁定兼容版本。stdout 只承载协议；stderr 独立排空；连接生命周期、异常和取消都必须有界。

## 3. 生命周期

每个实际 Task Run 独占逻辑 session；重试生成新 session；成功复用的 Task 不启动 Agent。同一 Task 人工回复使用同一 session，不跨 Task 共享上下文。

普通 Task：initialize -> new -> prompt -> 收集 agent_message_chunk -> stopReason -> 校验/归档 -> 结束进程。

交互 Task：轮次结束后识别业务 awaiting_input -> 保存 session/turn/产物及 pending request -> 关闭进程 -> Worker 释放 -> 用户提交 -> 原 Task 重新排队 -> initialize/load -> prompt 用户真实回复。loadSession 必须声明且真实跨进程恢复成功；load 的历史重放不进入当前轮结果。恢复失败不得静默创建新 session。若 TRAE 不支持可靠跨进程恢复，阻止迁移；另行评审常驻会话方案，不直接占住单 Worker。

原生 elicitation 是独立可选路径：ACP 请求尚未返回时不能关闭连接并假定可恢复；需验证 TRAE 是否暴露能力、能否由 Skill 触发以及取消语义。首期不依赖该能力。若以后支持常驻请求，必须单独管理连接、资源、请求失效和重启恢复。

## 4. 业务契约和状态机

协议 end_turn 不等于业务 completed。普通和交互任务统一采用 status/message（completed/awaiting_input/failed）；普通任务不允许 awaiting_input，严谨校验且不把自然语言或工具日志猜测为业务状态。ACP 不保证 Exec 的 output-schema；必须验证结构化输出可靠性，失败显式报告，不盲目续跑，不伪造用户确认。

end_turn -> 业务结果；max_tokens/max_turn_requests/refusal/RPC 错误 -> failed；cancelled -> 根据平台取消状态收敛；取消优先发 session/cancel，超时杀进程树。终态不可被迟到事件覆盖。

Execution queued -> running -> awaiting_input -> queued -> running -> succeeded/failed/cancelled；Task waiting 对应人工等待。独立 Approval 继续走现有调度，不调用 Agent。

## 5. 持久化与事件

沿用 output_json.interaction（protocol=acp, protocol_version, session_id, turn, active_seconds）及 pending_input_json（kind, task_run_id, request_id, turn, message）。回复以 execution/task/attempt/session/request 事务校验，消费一次。等待时不累计运行超时；恢复/执行/取消使用有界时限。进程执行后 DB 未提交的情况不盲目重放，避免副作用重复。旧 CLI 等待记录不自动当作 ACP session，升级前处理非终态；历史记录保留。

ACP updates 映射 agent.message.delta / agent.tool.started / agent.tool.updated / agent.plan.updated；保留 agent.log 与原业务 event helper。合并文本 chunk，隔离历史重放和工具输出。不得把工具日志混进最终结果。保留 event token、Task 归属校验、路径边界和归档去重。

## 6. 权限与安全

TRAE ACP 官方启动方式需本机验证；采用 default 权限模式进行探针，拒绝权限请求；不假定原 Exec sandbox/approval 参数有效，不默认 bypass。cwd 不是安全边界。生产必须验证 read-only/workspace-write 的实际能力及 Windows/Linux 差异，无法强制策略则拒绝执行或明确要求隔离环境。业务确认、工具权限审批和 Workflow Approval 分离。取消/超时清理所有子进程。

## 7. 实施阶段

P0：独立探针，验证 initialize、new/prompt、消息、跨进程 load；额外实测 Skill 加载/产物、权限隔离、取消、Elicitation、进程退出和离线安装。记录 CLI/SDK 版本、OS、能力、实际结果。真实环境通过之前不替换 Worker。
P1：ACP adapter + fake ACP server 测试；普通 Skill、事件、归档、取消/超时。
P2：多轮交互、session 持久化和恢复；真实 Skill 全流程；验证结构化业务结果。
P3：前端复用现有确认 UI，按需展示会话/工具事件；故障、重启、重复回复、迁移测试。
P4：验收后删除旧 Exec/Resume、临时最终结果文件和旧测试；更新 README/DESIGN。无长期双 Runtime 配置。

## 8. 验收门槛

- 普通 Skill 与现有归档/调度行为等价；独立 Approval 不变。
- 同一 Task 多轮与跨进程恢复，真实回复、历史重放隔离；恢复失败不静默重建。
- 重复/过期提交、取消竞态、超时、崩溃、断连、错误 stopReason、空结果、不合法业务结果、stderr 洪泛等均不误成功。
- Windows/Linux 权限、路径、进程树、工作区及离线依赖验证。
- lp-component-docs 收集 -> 人工确认/修改 -> 写作 -> 输出；保留每轮产物与历史。
- Fake ACP 测试和真实已登录 TRAE CLI 测试均通过；未验证能力标记未验证。

## 9. Phase 0 使用

探针见 scripts/acp_probe.py。仅用于独立实验，不接入 Worker，不变更生产配置。使用已登录的 TRAE CLI 2.0 和一次性空目录；在独立虚拟环境安装官方 SDK（agent-client-protocol）。运行：

    python scripts/acp_probe.py

默认生成临时工作区，发出纯文本记忆测试，拒绝工具权限请求，检查实际 Runtime 的跨进程恢复及业务 JSON。不自动授予权限；仍需在可信隔离环境运行，CLI 的 default 模式并非只读保证。探针结果不代表 Skill 加载、安全隔离、取消或 Elicitation 已验证。

参考：
- https://docs.trae.cn/cli_command-line-parameters
- https://agentclientprotocol.github.io/python-sdk/quickstart/
- https://agentclientprotocol.github.io/python-sdk/api-reference/
- https://github.com/agentclientprotocol/agent-client-protocol/blob/main/docs/protocol/v1/session-setup.mdx


## 10. 当前实验分支实现

已接入 ACP v1 单轮/轮次间多轮执行路径，注册表默认 ACP，无运行时 Exec fallback。旧实现仅保留用于既有回归测试，最终清理需在真实 CLI 验证后完成。SDK 固定 1.1.0。真实环境尚未验证 loadSession、权限隔离与输出稳定性。

实验实现将 documented --sandbox 和 --permission-mode default 一并传入 CLI；workspace-write 下传入独立 Scratch 的 --add-dir；Windows 不自动扩大到 danger-full-access。默认拒绝额外权限请求，原生 elicitation 未声明/未实现。请在隔离环境验证，不应据此宣称操作系统沙箱已生效。普通 Task、独立 Approval 和产物沿用现有调度语义；所有 Skill 结果严格校验单个 JSON，不自动续跑 in_progress。旧会话缺少 protocol=acp 时拒绝加载。

自动化测试使用真实 SDK 与独立 Fake ACP Server，覆盖跨进程恢复/历史消息隔离、正常输出、缺少能力、错误停止、取消和超时等。CI 配置对本实验分支启用 push 测试。


## 11. 第二轮 Review 修复

取消状态使用独立轮询线程和有限 SQLite 查询等待，ACP 循环只读取线程安全标志；事件使用最多 32 条批量写入。队列饱和时可省略高频诊断并记录计数，生命周期事件不得静默丢失。单轮 Agent 文本上限 2 Mi 字符，超限明确失败并建议文件产物；不截断最终业务结果。正常关闭 stdin 后单独观察主进程退出（最多 10 秒），再清理进程组/Job Object 后代。

普通与交互任务都要求 completed 才成功，failed、无效 JSON、普通任务 awaiting_input 均失败。既有 output_files 是可选归档匹配规则，不能直接变成必需交付物校验，否则会改变现有 Workflow 语义。必需产物契约不在此次修复范围内。

探针直接复用 run_turn、ACP 命令构建、进程管理及业务解析，在临时 Workspace/Scratch 中验证两轮跨进程恢复。它不验证真实 Skill、工具写入或沙箱隔离，必须另外实测。ACP 专用参数支持仍是验收阻塞项，不静默回退。
