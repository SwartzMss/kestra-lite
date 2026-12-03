# ACP Runtime 设计

当前实现：ACP-only，TRAE ACP v1，官方 Python SDK 1.1.0。已有使用者报告真实 TRAE + lp-component-docs 端到端通过，包含收集、人工确认、跨进程恢复、输出及归档；本分支收紧后的实现需复测。Windows 受限 Job Object 环境中的子孙进程清理与实际权限隔离仍未验收。

## 1. 职责边界

Kestra Lite 编排 Workflow、Task、Approval、Workspace、Artifact；TRAE Agent 执行 Skill；ACP 提供会话和通信。不接入其他 Agent 或模型 API。不把 ACP plan/tool call 当作 Workflow Task 或 Skill Phase。

## 2. 模块

Web → Store/Scheduler → Worker → TraeAcpAdapter → ACP Client → traecli acp serve。

| 模块 | 职责 |
| --- | --- |
| base.py | AgentAdapter 接口 |
| trae_acp.py | 任务入口、环境变量、业务结果 |
| acp_launch.py | 统一启动参数构建 |
| acp_client.py | initialize/new/load/prompt/cancel、消息聚合和协议事件 |
| acp_process.py | 进程生命周期、进程组及 Windows Job Object |
| acp_events.py | 有界事件队列、批量持久化和取消轮询 |
| prompt.py | 首轮/恢复轮业务上下文与统一平台约束（目录、事件工具、结果契约） |
| interaction.py | 严格业务结果校验及 Session ID 校验 |
| event_cli.py | 平台独立的业务步骤和产物上报 |

stdout 仅承载协议；stderr 独立收集。不保存 Agent 思考内容。没有其他执行协议或自动回退路径。

## 3. 会话和任务生命周期

每个实际 Task Run 独占 Session。重试生成新会话，复用成功 Task 不启动 Agent。普通任务执行一轮；交互任务可通过同一 Session 执行多轮。

普通任务：initialize → session/new → session/prompt → end_turn → 优雅退出 → 校验业务结果 → 归档并完成。

交互任务：当前 Prompt 结束并返回 awaiting_input → 优雅关闭进程 → 校验并归档本轮结果 → 持久化 Session ID、轮次和随机请求 ID → 释放 Worker → 用户回复 → 原 Task 重新排队 → initialize/session/load → session/prompt。必须声明 loadSession；加载失败不得静默创建新 Session。历史重放不计入本轮输出。

独立 Approval 仍由平台处理，不启动 Agent。原生 Elicitation 暂未实现，不依赖未验证的可选能力。

### 每轮 Prompt 组装

`_build_prompt(execution, helper_command, resume=...)` 是统一入口：首轮 `_initial_context` 包含 Skill 路径、任务、上游文本与归档引用、退回意见；恢复轮 `_resume_context` 只包含真实用户回复与继续当前 Task 的要求，原业务上下文由 session/load 恢复。

两条路径均追加同一 `_platform_context`，包含执行及人工交互约束、Workspace/Scratch 目录、`_progress_tools` 事件与产物工具、`_result_contract` 业务结果契约。每轮使用当前进程环境中的事件 Token 和 Task Run ID，不复用历史凭证。

若 Skill 定义了业务阶段，建议按实际执行调用 step-start / step-complete / step-fail；恢复后继续上报新阶段，未结束阶段沿用原步骤 ID，不重复启动已完成阶段。无明确业务阶段时无需拆分。事件可选，缺少阶段上报不导致失败，不参与调度；平台不解析 SKILL.md 或 ACP Tool Call 来推断业务阶段。

## 4. 业务完成契约

所有 Skill Task 最终提供唯一一个 JSON 结果对象，只允许 status 和非空 message。平台统一注入外层封装，Skill 要求的原始正文放入 message，不改变交付文件。普通任务仅允许 completed 或 failed；交互任务另允许 awaiting_input。解析器先尝试裸 JSON；否则仅接受回复末尾唯一一个明确标记为 json 的 Markdown 三反引号围栏，起止行独立，支持 LF/CRLF，闭合后只允许空白。前置正文允许摘要与确认卡，但不得出现其他围栏或 JSON 形态的对象（左花括号后为双引号或右花括号视为歧义）。围栏内容必须整体为一个 JSON 对象；拒绝散文中夹杂的裸 JSON、错误语言、多个对象、重复字段及非标准常量。message 内的正文、代码和 JSON 字符串内容不受该前缀规则限制。in_progress 不是终态。模型报告 completed 并不证明产物正确；output_files 是可选归档规则；非取消失败时尽力保留匹配文件。

end_turn 只表示协议轮次结束；业务 completed 才放行下游。其他 stopReason、协议错误和非法结果均不视为成功。取消先 session/cancel，超时清理进程树。

## 5. 持久化和事件

复用 output_json.interaction 中的 protocol=acp、session_id、turn、active_seconds，以及 pending_input_json。请求绑定当前 Task Run 和随机 request_id，一次消费；重启后等待状态保留，执行中的任务明确失败，不盲目重放 Prompt。非 ACP 未完成会话拒绝恢复，历史终态和产物保留。

ACP 消息、工具、计划、权限事件规范化后存入 agent.stream；日志界面格式化展示。业务阶段继续由 event_cli.py 上报。事件队列最多 512 条，每批最多 32 条；高频诊断饱和时允许省略并记录计数，生命周期事件不可静默丢弃。单轮文本上限 2 Mi 字符，超限明确失败。取消查询在独立线程，每次 SQLite 查询等待最多 1 秒，busy/locked 连续最多 5 次尝试，其他错误直接失败。事件写入校验当前 event token、Task 归属和运行状态。

## 6. 进程与权限

initialize/new/load 每次最多 30 秒（受单轮超时约束）；未配置单轮超时时 Prompt 无业务超时。正常关闭 stdin 后等待 Agent 主进程退出（最多 10 秒），再清理进程组或 Job Object 后代；异常退出不视为已可靠保存 Session。取消、超时和协议故障清理进程。

请求 read-only 或 workspace-write；后者可请求添加独立 Scratch 目录。内部高信任部署的 workspace-write 默认 permission-mode=bypass_permissions，可通过 KESTRA_ACP_PERMISSION_MODE 覆盖为 default / auto / bypass_permissions。启动命令和客户端使用同一解析出的有效权限模式；read-only 无条件回落到 default。仅 workspace-write 的 auto/bypass_permissions 在已知当前 Session 的 prompt 阶段自动批准，优先 allow_once，次选 allow_always；无允许选项、default、read-only 或非 prompt 阶段均拒绝；跨 Session 授权请求视为协议错误。授权成功/拒绝分别上报 agent.permission.granted/denied；拒绝使任务失败。此模式会降低权限确认要求，allow_always 可能形成持续授权，只用于可信内部隔离环境。ACP 模式下 --sandbox、--add-dir 的实际隔离效果须实机验证；不以 cwd 或权限回落作为安全保证，不自动移除权限参数重试。

## 7. 验收

- 普通 Skill、独立 Approval、交互 Skill 的收集/确认/修改/写作/输出。
- 同一 Task 多轮、跨进程 load、历史重放隔离和重复回复防护。
- 取消、超时、异常退出、权限拒绝、子进程清理、日志压力、非法结果。真实 Trae 的最终消息边界仍需验证：当前以最后一个新工具调用为候选边界，只按明确的末尾围栏解析，不猜测散文中的裸 JSON。
- Windows / Linux 实机权限隔离、Skill 加载和文件产物。
- 真实 TRAE Session 恢复和业务结果稳定性。

使用者报告执行 #16 在其实际部署中通过，恢复同一 Session 并归档 34.6 KB 设计文档；这是实机报告，不是当前提交的独立验收结果。Windows 受限 Job Object 偶发逃逸仍需独立复测，不能以一次测试通过认定消失。

## 8. 实机验证

安装并登录 TRAE CLI 2.0，安装项目依赖后在隔离环境运行：

    python scripts/acp_probe.py --mode single
    python scripts/acp_probe.py --mode interactive

探针复用实际启动参数、协议通信、进程管理和业务解析，在临时 Workspace/Scratch 中验证单轮严格 JSON 或多轮跨进程恢复。single 不要求 loadSession；interactive 要求 loadSession。可通过 --sandbox 和 --permission-mode 选择待测模式；未指定权限模式时沿用 Worker 的环境变量或默认值。探针是纯文本测试，不验证本机实际 Skill、工具执行和沙箱隔离。

参考：
- https://docs.trae.cn/cli_command-line-parameters
- https://agentclientprotocol.github.io/python-sdk/quickstart/
- https://agentclientprotocol.github.io/python-sdk/api-reference/
