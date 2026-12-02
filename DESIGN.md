# Kestra Lite 设计

## 产品定位

Kestra Lite 是面向 Agent / Skill 的轻量 Workflow Orchestrator，而不是 Wiki 生成器、Git 工作流工具或 TRAE CLI 的日志外壳。

核心职责是定义可复用 Workflow、创建 Execution、依据依赖关系调度 Task、管理执行状态，并将 Task Runs、Events 和 Artifacts 呈现在 Web 工作台。

## 独立 Task 模型（重构分支第一阶段）

显式声明 `type: skill` 的 Task 是一次独立 CLI 调用，不解析 SKILL.md 的阶段用于调度，不要求 Agent 上报 phase 事件，不强制 Markdown 产物。Skill 保持自身的业务职责。独立 `type: approval` Task 不启动 Agent；当前必须直接依赖一个显式 skill Task。上游成功后由 Worker 事务性地进入 awaiting_input；通过后将上游结果和意见作为该节点输出传递给下游。退回创建新的 Workflow Attempt，重跑上游及受影响的下游节点、保留历史产物并复用其他已成功任务。

```json
[
  {"id":"collect","type":"skill","skill":"collect-docs","prompt":"收集资料"},
  {"id":"review","type":"approval","depends_on":["collect"]},
  {"id":"write","type":"skill","skill":"write-docs","prompt":"编写文档","depends_on":["review"]}
]
```

本阶段在 Workflows 页面创建显式类型流程。尚未迁移无 type 的历史 Workflow 和单 Skill 快捷执行，旧阶段机制暂保留，后续迁移时再清理。确认不依赖 Agent 事件；Task 仍须正常退出并返回非空文本。上下文传递沿用既有文本输出机制和预算。审批暂不支持多个上游或自定义分支。

## 核心模型

| 模型 | 职责 |
| --- | --- |
| Workflow | 可复用的 Task 定义集合，包含 Task 元数据和依赖关系。 |
| Execution | 一次 Workflow 运行实例，固定 Workflow 版本、工作目录和执行状态。 |
| Task Run | Workflow 中一个 Task 的实际运行实例；Agent 阶段作为其子 Task Run。 |
| Event | Execution / Task Run 的状态变化、日志、Agent 原始输出和产物事件。 |
| Artifact | Task 输出文件及 Workflow 最终输出。 |

### Workflow Task Definition

当前使用最小 JSON 结构，不引入 YAML DSL 或可视化 DAG 编辑器：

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

当前支持 1–20 个 Task。创建时校验 Task ID 唯一性、Skill / Agent 字段、依赖引用完整性、自依赖和 DAG 无环性。timeout_seconds 为可选字段，范围 1–86400 秒；未设置时不限制该 Task 的执行时间。Workflow 创建后当前不提供编辑入口，避免修改已被 Execution 引用的定义。

## 执行架构

~~~text
Web UI
  │ create Workflow / Execution
  ▼
SQLite Repository
  │ queued Execution
  ▼
Workflow Worker
  │
  ├── claim ready Task
  ├── resolve dependency outputs
  └── Agent Adapter
         │
         └── TRAE CLI exec --json
                ├── raw JSONL -> Task Events
                └── Skill progress helper
                       ├── step_started / step_completed / step_failed
                       ├── phase_started / phase_completed
                       ├── log / message
                       └── artifact
                              │
                              └── confirm_after -> awaiting_input -> approve / revise
  │
  ▼
SQLite Repository
  │
  ▼
Web UI: Workflow / Execution / Task Runs / Events / Artifacts
~~~

### 控制面与执行面

- Web/API：接收 Workflow / Execution 请求、展示状态、接收经过 token 校验的 Agent 事件。
- Store / Scheduler：维护 Workflow 定义、Task Run 状态、依赖就绪判断和 Execution 生命周期。
- Worker：领取 Execution，按依赖关系逐个执行就绪 Task。
- Agent Adapter：隔离 CLI 的启动参数、工作目录和输出流差异。
- Agent / Skill：完成实际 Task；通过事件 helper 报告真实阶段。

当前只有一个本地 Worker。即使 DAG 中存在多个互不依赖的 Task，也按定义顺序串行执行；依赖关系控制可执行性，不代表并行能力。

## Task 调度

Task Run 状态：

- queued：依赖已满足，等待 Worker 执行。
- blocked：仍有未完成的上游依赖。
- running：Worker 正在调用 Agent。
- succeeded：Task 成功完成。
- failed：Task 执行失败。
- cancelled：因上游失败或 Execution 中断而未执行 / 被终止。

调度规则：

1. 无依赖 Task 在 Execution 创建时进入 queued。
2. 有依赖 Task 初始为 blocked。
3. Worker 领取一个 queued Task 并启动 Agent Adapter。
4. Task 成功后，Scheduler 检查依赖它的 Task；当所有直接依赖均 succeeded 时，将其从 blocked 转为 queued。
5. 上游 Task 失败时，当前 Execution 失败，其余 queued / blocked Task 标记为 cancelled；当前版本采用 fail-fast。
6. 所有 Task succeeded 后，Workflow 根 Task Run 和 Execution 才能进入 succeeded。

上游 Task 的最终文本输出会作为上下文传给直接依赖的下游 Task。当前不提供任意变量表达式、文件映射或复杂数据类型传递。

## Agent 阶段事件

Workflow Task 是引擎控制的调度单元；Agent 阶段是 Task 执行期间动态产生的子 Task Runs。

每次 Agent 调用都会获得当前 Task Run ID。事件 API 校验 Execution token 和 Task Run 归属 / 运行状态，避免一个 Task 的事件被错误挂到其他 Task。

TRAE CLI 的 --json 输出按原始行保存为 Agent stream，不对未公开的 CLI JSON 字段作假设。进度上报协议是平台自己的稳定契约。

Skill 阶段由平台在 Agent 启动前从 `SKILL.md` 解析并创建子 Task Run。Worker 将解析到的绝对文件路径传给 Agent，要求先读取该文件及其相对资源；阶段事件必须按声明顺序上报。标记 `confirm_after` 的阶段完成后，Execution 进入 `awaiting_input`，Agent 进程停止，等待用户确认或退回修改。

## 状态、重试与恢复

Execution 状态：queued、running、awaiting_input、cancelling、succeeded、failed、cancelled。

Task Run 状态：queued、blocked、running、waiting、succeeded、failed、cancelled；Skill 阶段还使用 not_reported 表示 Agent 未上报该阶段。

取消规则：排队中或等待人工确认的 Execution 可直接进入 cancelled；运行中的 Execution 先进入 cancelling，Worker 检测到请求后终止当前 TRAE CLI 进程树，再将当前 Task、未执行 Task 和 Workflow 根 Task Run 标记为 cancelled。取消请求会立即使 Agent event token 失效。Worker 收到 SIGTERM 时会先执行 Adapter 清理；Worker 在异常退出后重启时，会将遗留的 cancelling Execution 收敛为 cancelled。

人工确认规则：confirm_after 阶段完成后，当前 Workflow Task 和根 Task Run 进入 waiting，Execution 进入 awaiting_input。用户 approve 后从下一阶段继续；revise 会重新排队当前阶段并附带修改意见。必需确认阶段未完成时，Task 不允许成功结束。

超时规则：每个 Task 可独立配置 timeout_seconds（1–86400 秒）。TRAE Adapter 监控 CLI 运行时间，超时后终止 CLI 进程树并抛出 TimeoutError；当前 Task 和 Execution 进入 failed，后续 Task 不再执行。未配置时不限制执行时间。

重试支持两种粒度：

- 整次 Execution 重试：创建新的 Workflow Attempt，所有 Task 从头执行，历史 Attempt 保留。
- Task 级重试：仅允许在 Execution 失败后，对最新 Attempt 中失败的 Workflow Task 发起重试。创建新的 Workflow Attempt；已成功 Task 复制输出并标记 reused_from_task_run_id，不再次调用 Agent；失败 Task、其所有下游依赖 Task，以及 Fail-fast 时被取消但尚未执行的独立 Task 重新进入调度。依赖已复用成功结果的 Task 初始为 queued，依赖本轮待重试 Task 的节点初始为 blocked。历史 Task Runs、Agent 子步骤、Events 和 Artifacts 均保留。

每次重试仍创建新的 Workflow 根 Task Run，所有 Task Run 属于同一个 Workflow Attempt；复用结果通过 reused_from_task_run_id 指向来源 Task Run。

Worker 启动时会优先恢复带有待确认请求的 Execution，使其继续保持 awaiting_input；其他异常退出留下的 running Execution 标记为 failed。旧版单 Agent Execution 会在初始化时迁移为单 Task Workflow，历史终态记录保留。

## 安全与数据边界

- 每次 Execution 使用独立随机 event token；数据库只保存 token hash。
- Agent event API 只接受当前运行中的 Execution 的有效 token；进入 cancelling 后立即拒绝新的 Agent event。
- Agent event 必须关联当前正在运行的 Workflow Task。
- Artifact 只允许从本次 Execution 的工作目录内登记，拒绝越界路径，单文件限制 50 MiB，并按所属 Task Run / Attempt 展示。
- TRAE CLI Adapter 始终显式传入 `--ask-for-approval never`。非 Windows 平台保留执行指定的 `read-only` / `workspace-write` 沙箱模式；Windows 在 Adapter 层统一覆盖为 `danger-full-access`，不修改持久化的执行定义或用户 CLI 配置。单 Skill 默认在仅复制所选 Skill 的新工作区运行（默认 `workspace-write`），也可使用来源目录；DAG Workflow 默认在指定的已有目录运行（默认 `read-only`）。Windows 的新建工作区仅提供目录组织上的隔离，不是安全边界，Agent 可访问 Worker 用户权限范围内的其他文件。Worker 可独立保存最终文本产物。
- 每个 Execution 最多保留最近 10,000 条 Event；详情页按游标分页读取事件。
- SQLite 保存业务状态和事件；Artifact 文件存放在本地数据目录。

## 当前不做

- 并行 Task 调度和多 Worker。
- 条件分支、循环、动态 Task 生成和子 Workflow。
- YAML DSL、拖拽式 DAG 编辑器。
- 定时触发。
- Codex CLI / Claude Code 等其他 Agent Adapter；当前只维护 TRAE CLI Adapter。
- 复杂权限、用户体系和多租户。

## 后续演进顺序

1. 稳定 TRAE CLI 执行、Skill 阶段、人工确认和 Worker 生命周期。
2. 补齐 Event / Artifact 的历史查询、保留策略与磁盘清理。
3. 增强真实 TRAE CLI 环境下的端到端验证。
4. 只有真实场景需要时，再评估并行调度或其他 Workflow 能力；当前不扩展其他 Agent CLI。
