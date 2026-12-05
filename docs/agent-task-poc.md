# Agent Task：自主 Skill 编排 PoC

## 目标

在不更换 TRAE ACP Runtime、不改变现有 Skill Task 语义的前提下，验证一个 Agent Task 能否：

1. 在 Workflow 编辑器中配置多个允许调用的 Skill。
2. 在同一个 TRAE ACP Session 中自主决定调用哪些 Skill 及其顺序。
3. 按需读取 Skill 的 `SKILL.md` 和相对资源。
4. 让多个 Skill 通过同一个 Workspace 传递中间文件。
5. 将真实 Skill 调用记录为可视化的子 Task Run。
6. 将 Agent Task 声明的输出文件归档为 Artifact。

## 架构选择

### Runtime

继续使用现有 `TraeAcpAdapter` 和 ACP v1：

- 一个 Agent Task 对应一个 TRAE ACP Session。
- Agent 调用多个 Skill 不会创建新的 ACP Session。
- 多轮等待、恢复、取消、超时、沙箱和权限策略继续复用现有生命周期。
- 普通 Skill Task 不改变执行方式。

### Skill 发现和调用

PoC 使用现有的 `event_cli.py` 作为受控 Skill Registry 入口，而不是依赖尚未在 TRAE ACP 环境中验证的 MCP Server 注入能力。

| 命令 | 行为 |
| --- | --- |
| `skill-list` | 列出当前 Agent Task 白名单中的 Skill 名称和简介 |
| `skill-start --id ID --name NAME` | 校验授权、Skill 路径和 SKILL.md SHA-256，登记调用并返回 SKILL.md |
| `skill-resource --name NAME --path PATH` | 安全读取 Skill 目录内的 UTF-8 文本资源 |
| `skill-complete --id ID --summary TEXT` | 登记 Skill 调用成功 |
| `skill-fail --id ID --error TEXT` | 登记 Skill 调用失败 |

Agent 先根据名称和简介选择 Skill，再调用 `skill-start` 获取完整指令。它不需要在初始 Prompt 中加载所有 Skill 正文。

脚本资源可根据 `skill-start` 返回的 Skill 目录路径执行；普通文本引用可通过 `skill-resource` 读取。

### 授权边界

Agent Task 的 `skills` 字段是 Skill Registry 的白名单：

- Worker 在每个 ACP turn 开始时解析所选 Skill，并生成路径、简介和 SKILL.md SHA-256 清单。
- CLI helper 只允许加载本次任务白名单中的 Skill。
- 后端再次校验 `skill_started` 事件，拒绝非 Agent Task 或未授权 Skill。
- SKILL.md 在本轮清单生成后发生变化时，helper 拒绝加载与当前清单不一致的内容；跨人工等待轮次的不可变版本快照尚未实现。

这属于平台调用约束，不是操作系统安全边界。Agent 在现有 TRAE 沙箱权限内仍可能访问其他文件；真实隔离能力必须单独验证。PoC 不支持动态安装 Skill。

## Workflow Task 定义

Agent Task 使用以下定义：

```json
{
  "id": "agent-poc",
  "type": "agent",
  "name": "自主 Skill 编排",
  "agent": "trae",
  "skills": [
    "poc-repo-survey",
    "poc-architecture-analysis",
    "poc-final-report"
  ],
  "prompt": "依次使用三个 Skill 完成仓库调研和架构报告。",
  "output_files": ["poc/*.md"],
  "depends_on": [],
  "timeout_seconds": 1800,
  "interactive": true
}
```

其中：

- `skills` 必须包含 1–10 个不重复的 Skill 名称。
- Agent 只能通过 Registry 调用配置的 Skill。
- `output_files` 是 Agent Task 的最终归档规则。
- Skill 内部中间文件留在当前 Workspace，不自动成为 Workflow 输出。

## 上下文与产物

多个 Skill 共享：

- 当前 Agent Task 的 Workspace。
- 同一个 TRAE ACP Session。
- 当前会话中的对话上下文。

例如：

```text
Agent Task
  └─ TRAE ACP Session
       ├─ poc-repo-survey
       │    └─ poc/01-repo-survey.md
       ├─ poc-architecture-analysis
       │    ├─ 读取 01-repo-survey.md
       │    └─ poc/02-architecture.md
       └─ poc-final-report
            ├─ 读取前两个文件
            └─ poc/agent-result.md

平台只归档 output_files 匹配的最终文件。
```

本 PoC 暂不为 Agent Task 增加具名 inputs/outputs 声明，因此其文件可以归档为 Artifact，但还不能像已有 Skill I/O 契约一样，直接作为下游 Task 的具名绑定候选。这个能力留待下一阶段统一设计。

## 动态执行轨迹

后端新增三类事件：

- `skill_started`
- `skill_completed`
- `skill_failed`

它们会创建或更新 `task_runs.task_type = skill_call` 的子节点。每次调用有独立调用 ID，支持同一个 Skill 在一个 Agent Task 中被多次调用。

执行流程页展示 Skill 调用节点、状态、耗时、简介、摘要和失败原因；日志页保留对应事件。Agent Task 完成或失败时，未结束的 Skill 调用及其子步骤会被关闭。

只展示实际发生的调用，不展示模型内部思考过程。

## 手动验收

1. 按照 [示例安装说明](../examples/agent-task-poc/README.md)，安装三个 PoC Skill。
2. 重启 Web 进程，让 `/skills` 重新扫描。
3. 新建 Workflow，添加一个 Agent Task。
4. 选择三个 PoC Skill，设置 Prompt 和 `poc/*.md` 输出规则。
5. 运行后检查：
   - 三个 Skill 按实际调用顺序出现在执行轨迹中。
   - 每个 Skill 都有 started 和 completed 状态。
   - 后一个 Skill 能读取前一个 Skill 生成的文件。
   - `poc/agent-result.md` 出现在最终产物中。
   - 原有 Skill Task、Approval Task 和多轮 ACP 恢复不受影响。

## 本期边界与后续工作

### 本期包含

- Agent Task 定义和 Workflow Editor。
- TRAE ACP 单 Session 执行。
- 受控 Skill 列表、加载和资源读取。
- Skill 调用事件、执行树和摘要。
- Agent Task 输出文件归档。
- 示例 Skill 和自动化测试。

### 暂不包含

- MCP Server 注入。
- Skill 动态安装、修改和删除。
- 并行 Skill 调用。
- Agent 动态修改 Workflow DAG。
- Agent Task 的具名输入输出契约及下游绑定。
- Skill 目录全量不可变快照。

### 下一阶段建议

先在真实 TRAE ACP 环境跑通本 PoC，重点观察 Skill 工具命令是否稳定可用、权限策略是否允许读取用户级 Skill 目录、动态调用轨迹是否完整。通过后再设计 Agent Task 的具名 I/O 契约和 Skill 版本快照，不提前引入更复杂的 Runtime 抽象。
