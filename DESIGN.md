# Kestra Lite 设计

## 产品定位

Kestra Lite 是面向 Agent / Skill 的轻量 Workflow Orchestrator，而不是 Wiki 生成器、Git 工作流工具或 TRAE CLI 的日志外壳。

它借鉴 Kestra 的核心抽象：Workflow、Execution、Task Run、Worker、Outputs。核心职责是启动和管理执行、持久化状态变化、推进可控的任务生命周期，并把实际执行过程呈现在 Web 工作台。

## 核心模型

| 模型 | 职责 |
| --- | --- |
| Workflow | 可复用的 Skill + Agent 运行定义。当前由首次执行时自动登记，不要求用户编写 YAML / DSL。 |
| Execution | 一次运行实例，固定 Skill、Agent、输入任务和工作目录。 |
| Task Run | 一个 Agent 主任务，或 Agent 通过事件协议报告的动态步骤。 |
| Event | Execution / Task Run 的状态变化、日志、Agent 原始输出和产物事件。 |
| Artifact | 最终响应及 Agent 登记的工作目录文件。 |

Workflow 当前采用最小定义：

~~~json
{
  "type": "agent_skill",
  "skill": "code-review",
  "agent": "trae"
}
~~~

这不是通用 DAG DSL。它只描述当前 MVP 的执行入口，避免过早引入复杂流程配置。

## 执行架构

~~~text
Web UI
  │ create Execution
  ▼
SQLite Repository
  │ queued Execution
  ▼
Workflow Worker
  │
  ▼
Agent Adapter
  │
  ├── TRAE CLI exec --json
  │      └── raw JSONL -> Execution Events
  │
  └── Skill progress helper
         ├── step_started
         ├── step_completed / step_failed
         ├── log / message
         └── artifact
  │
  ▼
SQLite Repository
  │
  ▼
Web UI: Workflow / Execution / Task Runs / Events / Artifacts
~~~

### 控制面与执行面

- Web/API：接收执行请求、展示执行状态、接收经过 token 校验的 Agent 事件。
- Workflow Engine / Store：维护状态、领取队列、管理重试和 Task Run 关系。
- Worker：负责启动 Agent 进程，不决定 Skill 内部的业务内容。
- Agent Adapter：隔离 CLI 的启动参数、工作目录和输出流差异。
- Agent / Skill：完成实际工作；通过事件 helper 报告真实阶段。

当前只有一个本地 Worker 和 TRAE Adapter。未来增加 Codex / Claude 时，只新增 Adapter，不改 Execution 数据模型和 UI。

## 动态步骤的边界

Skill 的内部步骤可能由 Agent 自主规划，不一定能在启动前静态枚举。因此分为两层：

1. Agent 主任务：由 Kestra Lite 创建、调度和管理，保证每次 Execution 都有明确的 Task Run。
2. Skill 阶段：由 Agent 在执行时通过 step-start、step-complete、step-fail 上报，形成动态 Task Runs，可建立父子关系。

TRAE CLI 的 --json 输出按原始行保存为 Agent stream，不对未公开的 JSON 字段作假设。进度上报协议是平台自己的稳定契约。未上报的步骤不会由平台猜测或伪造。

## 状态与重试

Execution 状态：queued、running、succeeded、failed。

Task Run 状态：queued、running、succeeded、failed、cancelled。

当前重试粒度是整次 Agent Execution：保留之前的尝试记录，创建新的 Agent 主 Task Run。后续当存在由引擎控制的多个独立 Task 时，再增加单 Task 重试和依赖恢复。

Worker 启动时会把上次异常退出留下的 running Execution 标记为 failed，用户可以从 UI 重试。

## 安全与数据边界

- 每次 Execution 使用独立随机 event token；数据库只保存 token hash。
- Agent event API 只接受当前运行中的 Execution 的有效 token。
- Artifact 只允许从本次 Execution 的工作目录内复制，拒绝越界路径。
- TRAE CLI 的审批和沙箱策略沿用 CLI 配置，不由平台静默放宽。
- SQLite 保存业务状态和事件；Artifact 文件存放在本地数据目录。

## 当前不做

- 固定 Git 仓库或 Wiki 数据源。
- 面向某个具体业务的固定步骤。
- YAML 工作流 DSL 和可视化 DAG 编辑器。
- 多 Worker / 分布式队列。
- 自动计划 / 定时触发。
- 多 Agent 并行和子流程。
- 复杂权限、用户体系和多租户。

## 后续演进顺序

1. 稳定通用 Workflow / Execution / Task Run / Event / Artifact 模型。
2. 补充执行取消、超时、暂停 / 恢复和任务级重试。
3. 验证 Skill 进度上报协议在真实 TRAE CLI 场景中的可靠性。
4. 增加 Codex CLI / Claude Code Adapter。
5. 当出现多个真实工作流需要引擎控制顺序时，再引入最小声明式 DAG。
