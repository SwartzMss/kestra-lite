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
| `skill-start --id ID --name NAME` | 校验整个 Skill 快照，登记调用并返回快照中的 SKILL.md |
| `skill-resource --name NAME --path PATH` | 校验快照后，安全读取 Skill 目录内的 UTF-8 文本资源 |
| `skill-complete --id ID --summary TEXT` | 登记 Skill 调用成功 |
| `skill-fail --id ID --error TEXT` | 登记 Skill 调用失败 |

Agent 先根据名称和简介选择 Skill，再调用 `skill-start` 获取完整指令。它不需要在初始 Prompt 中加载所有 Skill 正文。

### Skill Snapshot

Worker 在 Agent Task 首次启动时，将每个授权 Skill 的完整目录复制到当前 Workspace 的保留目录 `.kestra/skill-snapshots/<task-id>/`，包括 `SKILL.md`、`scripts/`、`references/` 和其他资源；仅排除 Git 元数据目录 `.git/`。

- 每个 Skill 最多 1024 个文件，单文件最多 10 MiB，整个 Skill 目录最多 50 MiB。
- 拒绝 Skill 内容树中的符号链接和特殊文件；`SKILL.md` 入口文件也必须是普通文件。用户级 Skill 安装目录本身若为符号链接，会先解析实际目录再制作快照。
- 对相对路径、文件内容和可执行位生成目录 SHA-256；同时保存 `SKILL.md` 独立摘要。
- 快照清单持久化在当前 Task Run 定义中；人工等待恢复和同一 Workflow 内的重试继续使用同一份快照，不会悄悄切换到用户目录中的新版本。
- 每次 Registry 加载或读取资源时重新校验目录摘要；发现快照内容变化就拒绝继续加载。

脚本资源可根据 `skill-start` 返回的快照目录路径执行；普通文本引用可通过 `skill-resource` 读取。快照随 Execution Workspace 一起保留，删除执行记录时清理。

### 授权边界

Agent Task 的 `skills` 字段是 **平台 Skill Registry 的调用白名单**：

- Worker 只为 Workflow 声明的 Skill 创建快照。
- CLI helper 只会列出和加载本次任务的快照。
- 后端将 `skill_started` 的 Skill 名称、SKILL.md 摘要和目录摘要，与数据库中持久化的快照逐项核对，只接受与授权快照一致的声明。该校验不构成执行证明：它不能证明 Agent 确实执行了对应 Skill，也不能阻止 Agent 绕过 helper。

**这不是操作系统级隔离，也不是 ACP 工具权限边界。** 它约束的是通过 Kestra Lite Registry helper 发起的 Skill 调用，不能阻止 Agent 在现有 ACP 沙箱权限允许的范围内直接读取其他文件、运行其他可访问工具，或绕过 helper。若未来需要强制隔离，必须依赖独立 OS 用户/文件系统沙箱，或 TRAE 提供可验证的独立 Skill 搜索目录配置，不能靠 Prompt 实现。

PoC 不支持动态安装 Skill。真实 TRAE ACP 工具调用、脚本执行和 Windows/Linux 沙箱行为仍需在目标机器上进行实机验收。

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
  "prompt": "自主选择 Skill，完成仓库调研和架构报告。",
  "inputs": [
    {"name": "source", "required": false}
  ],
  "outputs": [
    {"name": "analysis", "path": "poc/analysis.md"},
    {"name": "report", "path": "poc/agent-result.md"}
  ],
  "output_files": ["poc/*.json"],
  "depends_on": [],
  "timeout_seconds": 1800,
  "interactive": true
}
```

其中：

- `skills` 必须包含 1–10 个不重复的 Skill 名称。
- Agent 只能通过 Registry 调用配置的 Skill。
- `inputs` / `outputs` 是 Agent Task 对 Workflow 暴露的具名 I/O 契约。
- `input_bindings` 从前置 Skill Task 或 Agent Task 的具名输出中选择来源，支持多来源绑定；必需输入必须有可用的前置输出。
- Agent 的具名输出会在完成时校验、归档，并成为下游 Task 的绑定候选。
- `output_files` 仍用于收集其他非具名文件；Skill 内部中间文件留在当前 Workspace，不自动成为 Workflow 输出。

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

平台校验并归档声明的具名输出，同时按 output_files 额外收集文件。
```

Agent Task 的具名输入输出与 Skill Task 使用同一套 Artifact、Binding 和完整性校验机制。区别仅在契约来源：Skill Task 从 SKILL.md 读取声明，Agent Task 在 Workflow 定义中声明。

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
4. 选择三个 PoC Skill，设置 Prompt、具名输入输出；如有额外交付文件，再配置 `output_files`。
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
- Agent Task 输出文件归档及具名 I/O 契约。
- 示例 Skill 和自动化测试。

### 暂不包含

- MCP Server 注入。
- Skill 动态安装、修改和删除。
- 并行 Skill 调用。
- Agent 动态修改 Workflow DAG。
- Skill 目录全量不可变快照。

### 下一阶段建议

下一阶段重点在真实 TRAE ACP 环境验收输入副本读取、声明输出生成和多轮等待恢复；同时保持 Skill 版本快照及权限边界，不引入新的 Runtime 抽象。
