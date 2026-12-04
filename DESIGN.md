# Kestra Lite 设计

## 产品定位

Kestra Lite 是面向 Agent / Skill 的轻量 Workflow Orchestrator，而不是 Wiki 生成器、Git 工作流工具或 Agent 日志外壳。

核心职责是定义可复用 Workflow、创建 Execution、依据依赖关系调度 Task、管理执行状态，并将 Task Runs、Events 和 Artifacts 呈现在 Web 工作台。

## ACP Runtime

所有 Skill Task 仅通过 TRAE ACP v1 运行；详细协议和验收要求见 [ACP 改造设计](docs/acp-runtime-design.md)。

## Skill 内部多轮交互

所有 Skill Task 统一执行多轮 ACP Prompt，不再提供单轮/多轮模式选择；旧定义中的 `interactive` 字段仅为兼容读取，后端统一规范为 `true`。Agent 每轮输出结构化 status/message；只有 completed 才释放下游，awaiting_input 归档本轮正文和匹配文件后持久化会话 ID、轮次及随机请求标识，根 Task 和当前 Skill Task 进入 waiting，Execution 进入 awaiting_input，关闭 Agent 进程并释放 Worker。回复只将原 Task 和根节点重新排队，续用同一个 Task Run、Attempt、工作区和 ACP 会话 ID；每轮请求标识防止旧表单重复提交。会话恢复能力以目标 TRAE ACP 为准，不支持则失败，不回退到新会话。该模式与独立 Approval Task 并存；独立审批仍位于两个 Task 之间。

## 独立 Task 模型

`type: skill` Task 使用可恢复的多轮 ACP Session；但不解析 SKILL.md 的阶段用于调度，不要求 Agent 上报 phase 事件，不强制 Markdown 产物。Skill 保持自身的业务职责。独立 `type: approval` Task 不启动 Agent；当前必须直接依赖一个 skill Task。上游成功后由 Worker 事务性地进入 awaiting_input；通过后将上游结果和意见作为该节点输出传递给下游。退回创建新的 Workflow Attempt，重跑上游及受影响的下游节点、保留历史产物并复用其他已成功任务。

```json
[
  {"id":"collect","type":"skill","skill":"collect-docs","prompt":"收集资料"},
  {"id":"review","type":"approval","depends_on":["collect"]},
  {"id":"write","type":"skill","skill":"write-docs","prompt":"编写文档","depends_on":["review"]}
]
```

所有执行来自显式 Workflow 定义。确认不依赖 Agent 事件；所有 ACP Skill Task 须正常结束并返回 status=completed 和非空 message 才成功（裸 JSON 或唯一末尾 json 围栏；详细解析边界见 ACP Runtime 设计）；交互任务另允许 awaiting_input，普通任务不允许。上下文传递沿用既有文本输出机制和预算。审批暂不支持多个上游或自定义分支。

## 核心模型

| 模型 | 职责 |
| --- | --- |
| Workflow | 可复用的 Task 定义集合，包含 Task 元数据和依赖关系。 |
| Execution | 一次 Workflow 运行实例，固定 Workflow 版本、工作目录和执行状态。 |
| Task Run | Workflow 中一个 Task 的实际运行实例；Agent 可选上报的子步骤作为其子 Task Run。 |
| Event | Execution / Task Run 的状态变化、日志、Agent 原始输出和产物事件。 |
| Artifact | Task 输出文件及 Workflow 最终输出。 |

### Workflow Task Definition

当前使用最小 JSON 结构作为唯一事实来源，不引入 YAML DSL。创建页面使用原生 JavaScript Task 卡片编辑同一个内存定义；只读 SVG Topology 和 JSON 均由该定义派生。编辑器通过 GET /skills 获取用户级 Skill 名称，通过 POST /workflows 提交定义，后端 validate_workflow_tasks 保持最终校验边界。定义态拓扑不复用执行态 flow_view；不引入拖拽画布或前端框架。

~~~json
[
  {
    "id": "map-module",
    "name": "梳理模块主线",
    "skill": "module-map",
    "agent": "trae",
    "prompt": "梳理模块入口、核心流程和关键接口。",
    "depends_on": [],
    "timeout_seconds": 1800
  },
  {
    "id": "write-doc",
    "name": "生成模块文档",
    "skill": "module-doc",
    "agent": "trae",
    "prompt": "根据上游结果生成模块文档。",
    "depends_on": ["map-module"]
  }
]
~~~

当前支持 1–20 个 Task。创建时校验 Task ID 唯一性、Skill / Agent 字段、依赖引用完整性、自依赖和 DAG 无环性。Skill Task 的 `timeout_seconds` 为可选字段，范围 1–86400 秒；未设置时不限制 Prompt 的业务执行时间；初始化、会话加载和退出仍有固定保护时限。可在 Workflows 列表中编辑定义。新定义用于之后创建的 Execution，已有 Execution 继续使用创建时保存的定义。


## Skill I/O Contract 与数据交接

Skill 是可复用的能力定义；Workflow 决定 Task 依赖和数据绑定；Artifact 是不可变的文件交接载体。平台不把整个上游对话历史拼入下游 Prompt，也不要求 Skill 知道调用者是谁。

### Skill 声明

在 SKILL.md Frontmatter 的 `metadata.kestra_lite` 声明具名文件输入输出：

```yaml
metadata:
  kestra_lite:
    inputs:
      - name: findings
        required: true
    outputs:
      - name: findings
        path: research/findings.json
```

- 输入字段：`name`、`required`（默认 true）。
- 输出字段：`name`、`path`；path 是精确 Workspace 相对文件路径。
- 名称仅允许字母开头，后续为字母、数字、点、下划线或连字符；同一 Skill 的输入名或输出名不可重复。
- 输入名称按大小写不敏感规则唯一；输入/输出名称不能使用 Windows 保留设备名或以点结尾，输出路径不能重名、大小写别名或形成文件/目录父子冲突。
- 输出路径拒绝绝对路径、盘符、父目录跳转、通配符及平台保留的 `.kestra/` 目录。
- 没有该元数据的 Skill 是合法的旧 Skill，继续使用原有文本和 Artifact 引用传递机制。

### Workflow 绑定

保存 Workflow 时，后端从用户级 Skill 目录解析声明，并将 I/O 契约快照写入 Workflow Task Definition。客户端不能伪造 Skill 声明，只提交有歧义时的显式绑定。

绑定格式：

```json
{
  "input_bindings": [
    {"input": "findings", "from_task": "review", "output": "findings"}
  ]
}
```

`depends_on` 决定调度顺序；`input_bindings` 决定消费哪个具名输出。匹配范围是 DAG 的传递前置节点。匹配规则：

1. 同名候选只有一个时自动绑定。
2. 有多个候选时，必需输入必须显式选择一个来源；可选输入允许留空。
3. 必需输入没有候选时拒绝保存。
4. Approval 不生产新文件，只透传其唯一直接上游 Skill 的具名输出。只有当 Approval 直接依赖输出生产 Task 时，才作为该输出的审批来源；多个并行审批节点分别构成独立候选，必需输入需显式选择。运行时跟随所选节点的 `approved_task_run_id` 解析被批准的 Task Run。
5. 不允许从无依赖关系的节点读取产物。

### Runtime Data Handoff

Task 成功前，Worker 将声明的 output path 合并到文件归档规则，并校验文件确实由当前 Task Run 生成且有对应 Artifact 版本。成功结果的 `output_json.named_outputs` 保存具名输出到 Artifact ID、源路径、SHA-256 和来源 Task Run 的映射。

下游 Task 领取时，Scheduler 根据 `input_bindings` 和上游 Task Run 的具名输出解析具体 Artifact，写入 `task_runs.resolved_inputs_json`。随后 Worker：

1. 校验 Artifact 属于当前 Execution，且归档文件路径在 Execution Artifact 根目录内。
2. 重新计算 SHA-256 和大小，防止归档内容变化。
3. 复制到 Workspace 的 `.kestra/inputs/task-run-<task_run_id>/`。
4. 在输入目录旁写入 `task-run-<task_run_id>.manifest.json`，记录输入名称、来源 Task Run、Artifact ID、摘要和媒体类型，避免与用户声明的 `manifest.json` 输入文件冲突。
5. 设置 `KESTRA_INPUTS` 与 `KESTRA_INPUT_MANIFEST`，并在每轮 Prompt 中列出输入路径和来源。

输入副本按 Task Run 隔离，归档 Artifact 不会直接暴露给 Agent 写入。平台生成的输入清单也视为只读，Worker 会在每轮结束时校验输入副本和清单完整性。平台保留 `.kestra/` 目录，文件输出扫描不得收集该目录。

### Approval、Retry 与 Reuse

- Approval 通过后，审批 Task Run 的 `approved_task_run_id` 指向被批准的上游 Task Run；下游解析具名输出时沿此关系读取对应版本。
- Approval 退回创建新 Attempt。重跑节点生成新的 named outputs；下游在新 Attempt 中重新解析。
- Task 级重试复用成功节点时，复用 Task Run 保留原始 `named_outputs` 和 Artifact ID；下游继续读取原版本，不按文件名选择最新产物。
- 每个下游 Task Run 保存实际 resolved input 来源；执行详情展示来源 Task、Task Run、Artifact ID 和摘要，供审计和故障排查。

本阶段只支持具名文件输入输出，不实现 JSONPath、表达式求值、数据转换或通用变量系统。

## 执行架构

~~~text
Web UI -> SQLite -> Worker
                     ├─ skill: TRAE ACP -> 输出 / 日志 / 可选子步骤
                     └─ approval: 持久化等待确认 -> approve / revise
                         ↓
                     调度下游 Task
~~~

### 控制面与执行面

- Web/API：接收 Workflow / Execution 请求、展示状态、接收经过 token 校验的 Agent 事件。
- Store / Scheduler：维护 Workflow 定义、Task Run 状态、依赖就绪判断和 Execution 生命周期。
- Worker：领取 Execution，按依赖关系逐个执行就绪 Task。
- Agent Adapter：封装 ACP 会话、启动参数、工作目录及事件流。
- Agent / Skill：完成实际 Task；可选通过事件 helper 报告真实子步骤。

当前只有一个本地 Worker。即使 DAG 中存在多个互不依赖的 Task，也按定义顺序串行执行；依赖关系控制可执行性，不代表并行能力。

## Task 调度

Task Run 状态：

- queued：依赖已满足，等待 Worker 执行。
- blocked：仍有未完成的上游依赖。
- running：Worker 正在执行当前任务。
- waiting：交互 Skill 等待用户回复，或 Approval 等待确认；Workflow 根节点同步等待。
- succeeded：Task 成功完成。
- failed：Task 执行失败。
- cancelled：因上游失败或 Execution 中断而未执行 / 被终止。

调度规则：

1. 无依赖 Task 在 Execution 创建时进入 queued。
2. 有依赖 Task 初始为 blocked。
3. Worker 领取一个 queued Task：Skill 每次领取运行一轮。交互 Skill 返回 awaiting_input 后释放 Worker，收到回复后同一 Task Run 重新排队。Approval 则等待人工确认或退回。
4. Task 成功后，Scheduler 检查依赖它的 Task；当所有直接依赖均 succeeded 时，将其从 blocked 转为 queued。
5. 上游 Task 失败时，当前 Execution 失败，其余 queued / blocked Task 标记为 cancelled；当前版本采用 fail-fast。
6. 所有 Task succeeded 后，Workflow 根 Task Run 和 Execution 才能进入 succeeded。

上游 Task 的最终文本和已登记归档文件引用继续传给直接依赖的下游 Task（含审批及历史复用链）。内联文本共 30000 字符预算，各依赖共享预算。具名文件通过 Skill I/O Contract 显式绑定和物化；声明输出必须成功归档，旧的 output_files 仍只是额外归档规则。当前不提供任意变量表达式、JSONPath、文件映射或复杂数据类型传递。

## Agent 可选进度事件

Workflow Task 是引擎控制的调度单元；Agent 子步骤是可选展示记录，不参与调度。

每次 Agent 调用都会获得当前 Task Run ID。事件 API 校验 Execution token 和 Task Run 归属 / 运行状态，避免一个 Task 的事件被错误挂到其他 Task。

ACP 通知映射为 agent.stream，日志前端识别消息、工具、计划及权限事件。Session ID 由 session/new 获取，session/load 历史重放不计入新轮次输出。业务阶段仍通过平台事件 helper 上报。

Worker 将解析到的绝对 Skill 路径传给 Agent。首轮与恢复轮统一注入平台约束（目录、进度及产物工具、结果契约）；恢复轮使用真实用户回复与原 Session 历史，不重复发送首轮业务上下文。业务阶段由 Skill 自主上报，平台不解析、不推断、不强制上报，不限制产物为 Markdown。

## 状态、重试与恢复

Execution 状态：queued、running、awaiting_input、cancelling、succeeded、failed、cancelled。

Task Run 状态：queued、blocked、running、waiting、succeeded、failed、cancelled；历史阶段记录仍可展示。

取消规则：排队中或等待人工确认的 Execution 可直接进入 cancelled；运行中的 Execution 先进入 cancelling，Worker 检测到请求后优先 session/cancel，再终止 ACP 进程树，再将当前 Task、未执行 Task 和 Workflow 根 Task Run 标记为 cancelled。取消请求会立即使 Agent event token 失效。Worker 收到 SIGTERM 时会先执行 Adapter 清理；Worker 在异常退出后重启时，会将遗留的 cancelling Execution 收敛为 cancelled。

人工确认规则：Approval Task 到达后，审批节点和根 Task Run 进入 waiting，Execution 进入 awaiting_input。确认请求必须绑定具体审批 Task Run ID；旧页面提交被拒绝。通过后审批节点成功并将意见及上游结果传递给下游；退回创建新 Attempt，重跑上游及受影响节点。

超时规则：每个 Skill Task 可独立配置 `timeout_seconds`（1–86400 秒）。ACP Adapter 监控单轮执行时间，超时后取消 Prompt 并清理 Agent 进程树并抛出 TimeoutError；当前 Task 和 Execution 进入 failed，后续 Task 不再执行。未配置时 Prompt 无业务超时；initialize/new/load 每次请求最多 30 秒，正常退出等待最多 10 秒，另有取消、清理和日志写入保护时限。所有 ACP Task 要求明确业务结果；in_progress 和其他无效输出失败，不自动续跑。超时按单轮 Skill 交互计算；等待 Skill 回复或 Approval 决定均无时限。时间线累计正常返回和失败轮次的执行耗时，排除人工等待。

重试支持两种粒度：

- 整次 Execution 重试：创建新的 Workflow Attempt，所有 Task 从头执行，历史 Attempt 保留。
- Task 级重试：仅允许在 Execution 失败后，对最新 Attempt 中失败的 Workflow Task 发起重试。创建新的 Workflow Attempt；已成功 Task 复制输出并标记 reused_from_task_run_id，不再次调用 Agent；失败 Task、其所有下游依赖 Task，以及 Fail-fast 时被取消但尚未执行的独立 Task 重新进入调度。依赖已复用成功结果的 Task 初始为 queued，依赖本轮待重试 Task 的节点初始为 blocked。历史 Task Runs、Agent 子步骤、Events 和 Artifacts 均保留。

每次重试仍创建新的 Workflow 根 Task Run，所有 Task Run 属于同一个 Workflow Attempt；复用结果通过 reused_from_task_run_id 指向来源 Task Run。

Worker 重启后独立审批和有效 ACP 会话的人工等待仍保持 awaiting_input；异常退出留下的 running Execution 标记为 failed。不兼容的未完成会话拒绝恢复，历史记录和产物保留。

## 安全与数据边界

- 每次 Execution 使用独立随机 event token；数据库只保存 token hash。
- Agent event API 只接受当前运行中的 Execution 的有效 token；进入 cancelling 后立即拒绝新的 Agent event。
- Agent event 必须关联当前正在运行的 Workflow Task。
- Artifact 只允许从本次 Execution 的工作目录内登记，拒绝越界路径，单文件限制 50 MiB，并按所属 Task Run / Attempt 展示。
- ACP Adapter 请求 read-only / workspace-write。内部高信任部署的 workspace-write 默认 bypass_permissions，可由 KESTRA_ACP_PERMISSION_MODE 覆盖为 default / auto / bypass_permissions。auto 和 bypass_permissions 仅在当前 Session 的 Prompt 内自动批准允许选项；default 与 read-only 拒绝额外工具授权，read-only 始终请求 default。业务确认不代表工具授权。实际沙箱隔离仍需实机验证，不将 cwd 或请求的模式当作安全边界。
- 每个 Execution 最多保留最近 10,000 条 Event；详情页按游标分页读取事件。
- SQLite 保存业务状态和事件；Artifact 文件存放在本地数据目录。

## 当前不做

- 并行 Task 调度和多 Worker。
- 条件分支、循环、动态 Task 生成和子 Workflow。
- YAML DSL、拖拽式 DAG 编辑器。
- 定时触发。
- Codex CLI / Claude Code 等其他 Agent Adapter；当前只维护 TRAE ACP Adapter。
- 复杂权限、用户体系和多租户。
