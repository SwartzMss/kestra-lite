# Kestra Lite

**Kestra Lite 是一个面向 Agent / Skill 的轻量工作流编排与执行工作台。**

它不绑定 Git、Wiki 或某个具体业务。用户可以直接运行单个 Skill，也可以把多个 Skill Task 组合成 Workflow，声明依赖关系，由 Worker 按依赖顺序执行。

## 核心概念

| 概念 | 含义 |
| --- | --- |
| Workflow | 可复用的 Task 定义集合，可描述多个 Skill Task 及其依赖关系。 |
| Execution | 一次 Workflow 运行实例，保存输入、状态、时间和最终输出。 |
| Task Run | Workflow 中一个 Task 的实际运行实例，或 Agent 在 Task 内上报的阶段 / 子步骤。 |
| Event | 状态变化、日志、Agent 原始输出和产物登记等执行事件。 |
| Artifact | Agent 生成并登记的文件，以及 Task / Workflow 最终输出。 |
| Worker | 领取 Execution，按依赖关系调度 Task，并调用对应 Agent Adapter。 |

## 当前能力

- Web 创建单个 Skill Execution。
- Web 创建多 Task Workflow，支持声明 Task 依赖。
- 校验重复 ID、缺失依赖、自依赖和循环依赖。
- 按拓扑依赖顺序调度 Task；上游 Task 输出会传递给直接依赖的下游 Task。
- 单 Worker 顺序执行；独立 Task 当前也按顺序运行，不做并行调度。
- TRAE CLI 2.0 Adapter：使用非交互式 traecli exec --json，Windows 使用 `danger-full-access`，其他平台按执行指定沙箱模式；审批策略为 `never`。
- 捕获 CLI JSONL 输出流，作为原始 Agent 事件保存，不猜测或依赖未公开的事件字段。
- 自动发现项目级 / 用户级 Skill，并读取 SKILL.md 中声明的执行阶段；阶段会在 Agent 启动前展示，不要求 Skill 自己创建阶段记录。
- Agent 按 Kestra Lite 注入的协议上报阶段开始 / 完成；遇到声明的人工确认点时自动暂停 Execution，用户确认或退回修改后继续执行。
- Artifact 关联到具体 Task Run，并在 Web 中查看和下载。
- SQLite 持久化 Workflow、Execution、Task Run、Event 和 Artifact。
- Worker 单实例锁、失败状态、Task 级重试和整次 Execution 重试。
- Task 级重试复用已成功 Task 的输出，只重跑失败节点、其下游节点及 Fail-fast 时尚未执行的 Task。
- 支持取消排队中的 Execution，或请求 Worker 终止正在运行的 Agent 进程。
- 支持为每个 Workflow Task 配置超时时间；超时会终止 TRAE CLI 进程树并将 Task 标记为失败。
- 执行详情轮询更新执行状态、Task、日志和产物；终态页面也会继续分页读取未展示的事件。
- 每个 Execution 保留最近 10,000 条 Event，避免长时间运行导致 SQLite 事件表无限增长；Artifact 展示所属 Workflow Attempt。

## 本地启动

需要 Python 3.10 或更新版本，以及已安装并登录的 TRAE CLI 2.0。

~~~powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m uvicorn orchestrator.api.web:app --host 127.0.0.1 --port 8000
~~~

在另一个终端启动 Worker：

~~~powershell
.\.venv\Scripts\python.exe -m orchestrator.worker
~~~

Linux / macOS 将 Python 路径替换为 .venv/bin/python。

打开 http://127.0.0.1:8000：

- Executions：直接启动一个 Skill，填写任务描述和工作目录。
- Workflows：创建多个 Skill Task，配置依赖关系，然后指定工作目录启动一次 Execution。

## Workflow 定义

Workflow 页面使用一个轻量 JSON Task Definition，不要求编写 YAML，也不需要单独维护 DSL 文件。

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

字段说明：

- id：Workflow 内唯一 Task ID。
- name：Task 展示名称。
- skill：TRAE CLI 可访问的 Skill 名称。
- agent：当前固定为 trae。
- prompt：本 Task 的具体任务描述。
- depends_on：前置 Task ID 数组；为空表示没有依赖。
- timeout_seconds：可选，1–86400 秒；不填写表示不限制 Task 执行时间。

一个 Workflow 最多包含 20 个 Task。依赖必须指向已定义 Task，且不能存在循环。执行时，上游 Task 的最终文本输出会作为上下文传给直接依赖的下游 Task。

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

## Skill 接入要求

普通 Skill 不必添加 Kestra Lite 专属阶段声明或上报代码即可尝试运行；阶段展示、人工确认和文件产物登记属于可选增强能力。接入前需要满足以下条件：

- Skill 目录内有可读取的 UTF-8 `SKILL.md`。
- Skill 名称以字母或数字开头，只包含字母、数字、点、下划线和连字符，总长度为 1–80 个字符。
- 当前只支持 TRAE CLI Adapter。Skill 依赖的工具、登录状态和运行环境需要在 Worker 所在环境准备好，平台不会自动安装依赖或转换其他 Agent 专用指令。
- Web 创建 Execution 时和 Worker 执行 Task 时都会查找 Skill。两者需要能访问同一工作目录和所需 Skill；若使用用户级 Skill，应注意两者的运行用户是否一致。

Skill 按以下顺序查找，使用第一个找到的文件：

1. 工作目录下的 `.trae/skills/<name>/SKILL.md`。
2. 工作目录下的 `.agents/skills/<name>/SKILL.md`。
3. 工作目录下的 `.trae-cn/skills/<name>/SKILL.md`。
4. 当前进程用户目录下的 `~/.trae-cn/skills/<name>/SKILL.md`。
5. 当前进程用户目录下的 `~/.trae/skills/<name>/SKILL.md`。
6. 当前进程用户目录下的 `~/.agents/skills/<name>/SKILL.md`。

**平台解析与 Agent 加载是两个动作。** Worker 会把最终解析出的 `SKILL.md` 绝对路径显式传给 Agent，并要求 Agent 开始工作前读取该文件，避免仅凭名称猜测 Skill 内容或误用其他目录中的同名 Skill。Worker 用户必须能够访问这个路径。

### 执行权限与输出

从网页运行单个 Skill 时，默认复制所选 Skill 到新工作区；新目录不复制原项目的其他文件。也可直接使用来源目录。单 Skill 的默认沙箱模式为 `workspace-write`，DAG Workflow 在指定的已有目录默认使用 `read-only`。审批策略始终为 `never`。删除执行会清理本次自动新建的工作区；用户选择的已有目录会保留。

**Windows 兼容策略：** 为规避 TRAE CLI 文件系统沙箱在 Windows 下的兼容问题，Adapter 对所有执行显式使用 `--sandbox danger-full-access --ask-for-approval never`，包括原本为 `read-only` 的 Workflow。新建工作区与使用来源目录仅决定启动工作目录，不构成文件系统安全边界；Agent 可读写 Worker 用户有权限访问的其他文件。此模式不会提升操作系统权限，也不修改用户的 `traecli.toml`。仅应在可信的本地环境执行可信 Skill。Linux / macOS 等非 Windows 平台仍使用原本的沙箱模式。

Task 必须让 CLI 生成非空的最终消息，Worker 会将其保存为 Markdown 产物，并作为直接下游 Task 的文本上下文。这个文件由 Worker 保存，不代表 Agent 获得了工作目录写入权限。当前尚无结构化输出 Schema 校验。

| 需要的能力 | Skill / Agent 需要配合的内容 |
| --- | --- |
| 基本执行与最终回答 | TRAE 能加载 Skill，并生成非空最终消息；无需声明阶段。 |
| 预先展示阶段 | 在 `SKILL.md` 中声明阶段，或使用下文支持的阶段标题。 |
| 实时步骤与阶段进度 | Agent 实际调用平台注入的事件工具上报进度。 |
| 阶段人工确认 | 声明确认点，并由 Agent 上报对应阶段完成事件。 |
| 文件产物下载 | 文件已存在于工作目录内，再调用 `artifact` 登记；单文件不超过 50 MiB。 |

事件工具的命令前缀和调用说明由平台注入提示词，不要求每个 Skill 重复编写；但 Agent 必须实际调用工具，上报进度才会生效。事件工具通过 HTTP 访问 Web 服务，需要保证 Agent 执行环境可访问配置的事件端点。

## Skill 阶段上报

Skill 内部步骤仍由 Agent 自主执行，平台不会根据自然语言臆测步骤。每次 Task 调用都会获得独立的 Task Run 上下文，事件和 Artifact 会关联到当前 Task。

Agent 可以在真实阶段开始 / 完成时调用：

~~~bash
python "<event-helper-path>" step-start --id analyze --name "分析输入"
python "<event-helper-path>" step-complete --id analyze --output-json '{"files": 3}'
python "<event-helper-path>" log --step-id analyze --message "已完成入口梳理"
python "<event-helper-path>" artifact --path "report.md"
~~~

也支持 step-fail 和 --parent 子步骤关系。未上报的阶段不会被伪造；没有使用上报协议的 Skill 仍可运行，页面会显示 Workflow Task、CLI 原始输出和最终产物。


### Kestra Lite 阶段声明

Skill 可以在正文中增加可选的阶段声明，不改变 TRAE 的标准 Skill 格式：

~~~~markdown
## Kestra Lite Workflow

~~~json
{
  "phases": [
    {
      "id": "collect",
      "name": "收集",
      "confirm_after": true,
      "confirmation_message": "请确认收集结果，确认后进入写作。"
    },
    { "id": "write", "name": "写作" },
    { "id": "output", "name": "输出" }
  ]
}
~~~
~~~~

也可使用 `## Phase 1: 分析输入` 或 `## 阶段一：分析输入` 这类二至四级标题自动识别阶段；对应阶段正文包含“等待用户确认”或“用户确认后继续”等明确表达时，会识别为确认点。显式 JSON 声明优先。阶段最多 20 个，ID 必须唯一；声明格式错误会阻止创建或执行，而不是忽略声明。

阶段列表会在 Agent 启动前生成到执行详情中。Kestra Lite 会要求 Agent 在阶段开始 / 完成时调用 phase-start / phase-complete。收到 confirm_after 为 true 的阶段完成事件后，Worker 会停止当前 CLI 进程并进入“等待人工确认”。用户确认或退回修改后，平台重新启动 CLI，并将阶段摘要和人工意见传入提示词，要求继续下一阶段或重新执行当前阶段；这不是恢复原来的 Agent 会话。

需要强制上报的阶段可以设置 `"require_report": true`。如果 Agent 结束时这类阶段没有上报完成，Task 会失败。普通阶段未上报时仍会显示为 `not_reported`。

需要生成文本产物时，可以为每个阶段声明不同的 `output_file`，例如 `"draft.md"`。这类 Skill 需要在新工作区运行。每次调用 TRAE 只生成一个阶段的 Markdown 正文并返回 `{"markdown":"正文"}`；Worker 保存文件、登记产物并推进阶段。声明了 `confirm_after` 的阶段会在文件可下载后暂停，确认后才进入下一阶段。

## 配置与数据

- 不需要 KESTRA_LITE_REPO 或 KESTRA_LITE_WIKI_API。
- KESTRA_LITE_DATA 可选，用于指定 SQLite 和产物存储目录；默认是当前目录下的 .kestra-lite/。
- KESTRA_LITE_BASE_URL 可选，只有 Web 与 Worker 之间不能通过默认的 http://127.0.0.1:8000 通信时才需要设置。
- TRAE CLI 的模型和登录配置遵循 CLI 自身配置；Kestra Lite 显式传入对应平台的沙箱模式和 `--ask-for-approval never`。

## 项目结构

~~~text
kestra-lite/
├── src/
│   └── orchestrator/
│       ├── adapters/
│       │   └── agents/       # Agent Runtime Adapter 与注册表
│       ├── api/              # Web 与 Agent event API
│       ├── storage/          # Workflow / Execution / TaskRun 持久化和调度
│       ├── ui/               # 执行工作台
│       ├── event_cli.py      # Skill 进度上报工具
│       └── worker.py         # Workflow Worker
├── tests/
└── .github/workflows/        # 自动化测试
~~~

## 当前边界

当前版本是单机 MVP：一个本地 Worker、SQLite、TRAE CLI Adapter。Workflow 支持静态依赖 DAG 和顺序调度，但不支持并行 Task、条件分支、循环、子 Workflow、多 Worker、定时触发或其他 Agent CLI Adapter。人工确认暂停 / 恢复仅作用于声明了确认点的 Skill 阶段。

当前已支持任务级重试；后续可扩展更多 Agent Adapter，只有真实场景需要时，再考虑并行调度与条件分支。
