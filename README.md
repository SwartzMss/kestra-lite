# Kestra Lite

**Kestra Lite 是一个面向 Agent / Skill 的轻量工作流编排与执行工作台。**

它不绑定 Git、Wiki 或某个具体业务。用户将一个或多个 Skill Task 组成 Workflow，声明依赖关系，由 Worker 按依赖顺序执行。

## 核心概念

| 概念 | 含义 |
| --- | --- |
| Workflow | 可复用的 Task 定义集合，可描述多个 Skill Task 及其依赖关系。 |
| Execution | 一次 Workflow 运行实例，保存输入、状态、时间和最终输出。 |
| Task Run | Workflow 中一个 Task 的实际运行实例，或 Agent 在 Task 内可选上报的子步骤。 |
| Event | 状态变化、日志、Agent 原始输出和产物登记等执行事件。 |
| Artifact | Agent 生成并登记的文件，以及 Task / Workflow 最终输出。 |
| Worker | 领取 Execution，按依赖关系调度 Task，并调用对应 Agent Adapter。 |

## 当前能力

- Web 创建并运行单 Task 或多 Task Workflow，支持声明 Task 依赖。
- 校验重复 ID、缺失依赖、自依赖和循环依赖。
- 按拓扑依赖顺序调度 Task；上游 Task 输出会传递给直接依赖的下游 Task。
- 单 Worker 顺序执行；独立 Task 当前也按顺序运行，不做并行调度。
- TRAE CLI 2.0 Adapter：使用非交互式 traecli exec --json，Windows 使用 `danger-full-access`，其他平台按执行指定沙箱模式；审批策略为 `never`。
- 捕获 CLI JSONL 输出流，作为原始 Agent 事件保存，不猜测或依赖未公开的事件字段。
- 自动发现运行账号的用户级 Skill；每个 Skill Task 独立调用一次 TRAE CLI，不解析 Skill 内部阶段。
- 独立 Approval Task 由 Worker 暂停调度，不依赖 Agent 上报；通过或退回后继续。
- Artifact 关联到具体 Task Run，并在 Web 中查看和下载。
- SQLite 持久化 Workflow、Execution、Task Run、Event 和 Artifact。
- Worker 单实例锁、失败状态、Task 级重试和整次 Execution 重试。
- Task 级重试复用已成功 Task 的输出，只重跑失败节点、其下游节点及 Fail-fast 时尚未执行的 Task。
- 支持取消排队中的 Execution，或请求 Worker 终止正在运行的 Agent 进程。
- 支持为每个 Skill Task 配置超时时间；超时会终止 TRAE CLI 进程树并将 Task 标记为失败。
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

- Workflows：创建一个或多个 Skill Task，配置依赖关系，从可用列表选择 Skill，点击运行即可创建 Execution。
- 执行记录：查看、取消、重试或删除已有 Execution。

## Workflow 定义

Workflow 页面使用可视化定义编辑器，不需要手写 JSON 或 YAML：

1. 点击 Workflows 页右上角「创建 Workflow」，输入名称，页面会自动加载可用 Skill。
2. 添加 Skill Task 时选择 Skill、填写 Prompt，并按需设置超时和依赖。添加人工确认节点时选择一个前置 Skill Task，并填写确认消息。
3. 查看实时 Topology 及只读 JSON 预览，确认无误后点击右上角「保存」，或点击「取消」返回列表。
4. 在 Workflow 列表点击「运行」，系统自动新建独立工作区并打开执行详情。

Task ID 自动生成；调整卡片顺序不改变依赖，但会影响同时就绪节点的执行先后；未填写展示名称时默认使用 Skill 名或 Task ID。新增节点默认依赖上一节点（审批仅可依赖一个 Skill）；被引用的节点须解除依赖后才能删除。已有 Workflow 暂不支持编辑。底层仍是同一个 JSON Task Definition，示例如下。CI 额外运行 Node 数据模型测试和 Chromium 浏览器交互测试；Playwright 仅为测试依赖，不进入运行时。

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
- `timeout_seconds` 仅适用于 Skill Task，可选范围为 1–86400 秒。留空时不限制 CLI 执行时间。Approval Task 等待人工决定，没有等待时限。

一个 Workflow 最多包含 20 个 Task。依赖必须指向已定义 Task，且不能存在循环。执行时，上游 Task 的最终文本及归档文件引用会作为上下文传给直接依赖的下游 Task。内联文本共享 30000 字符预算；归档文件读取仍受当前沙箱权限限制。

## 独立 Task 模型

`type: skill`（默认）的 Task 是一次独立 CLI 调用，不解析 SKILL.md 的阶段用于调度，不要求 Agent 上报 phase 事件，不强制 Markdown 产物。Skill 保持自身的业务职责。独立 `type: approval` Task 不启动 Agent；当前必须直接依赖一个 skill Task。上游成功后由 Worker 事务性地进入 awaiting_input；通过后将上游结果和意见作为该节点输出传递给下游。退回创建新的 Workflow Attempt，重跑上游及受影响的下游节点、保留历史产物并复用其他已成功任务。

```json
[
  {"id":"collect","type":"skill","skill":"collect-docs","prompt":"收集资料"},
  {"id":"review","type":"approval","depends_on":["collect"]},
  {"id":"write","type":"skill","skill":"write-docs","prompt":"编写文档","depends_on":["review"]}
]
```

所有新执行均由显式 Workflow 定义创建。旧 Skill 快捷定义不再展示或启动，历史 Execution、日志及产物保留。旧版 Skill 内部审批不再支持；切换版本前停止 Worker，保留历史记录，未完成的旧审批会在 Worker 恢复时标记失败。确认不依赖 Agent 事件；Task 仍须正常退出并返回非空文本。上下文传递沿用既有文本输出机制和预算。审批暂不支持多个上游或自定义分支。

## Skill 接入要求

Skill 无需添加 Kestra Lite 专属阶段声明或上报代码。确认点必须定义在 Workflow 中；文件产物登记可选。接入前需要满足以下条件：

- Skill 目录内有可读取的 UTF-8 `SKILL.md`。
- Skill 名称以字母或数字开头，只包含字母、数字、点、下划线和连字符，总长度为 1–80 个字符。
- 当前只支持 TRAE CLI Adapter。Skill 依赖的工具、登录状态和运行环境需要在 Worker 所在环境准备好，平台不会自动安装依赖或转换其他 Agent 专用指令。
- Web 和 Worker 以同一个操作系统账号运行，并能访问相同的用户级 Skill 安装目录。发现和解析均按以下顺序进行，同名 Skill 优先使用靠前的位置。

1. `~/.trae-cn/skills/<name>/SKILL.md`
2. `~/.trae/skills/<name>/SKILL.md`
3. `~/.agents/skills/<name>/SKILL.md`

**平台解析与 Agent 加载是两个动作。** Worker 会把最终解析出的 `SKILL.md` 绝对路径显式传给 Agent，并要求 Agent 开始工作前读取该文件，避免仅凭名称猜测 Skill 内容或误用其他目录中的同名 Skill。Worker 用户必须能够访问这个路径。

### 执行权限与输出

每次点击「运行」都会创建一个空工作区。同一次 Execution 的所有节点、审批恢复和重试共用该目录。Worker 将已安装 Skill 的绝对路径传给 TRAE CLI，配套脚本和资源按 Skill 文件所在目录定位，任务文件写入工作区。删除执行时会清理该工作区。

**Windows 兼容策略：** 为规避 TRAE CLI 文件系统沙箱在 Windows 下的兼容问题，Adapter 对所有执行显式使用 `--sandbox danger-full-access --ask-for-approval never`，包括原本为 `read-only` 的 Workflow。独立工作区仅决定启动工作目录，不构成文件系统安全边界；Agent 可读写 Worker 用户有权限访问的其他文件。此模式不会提升操作系统权限，也不修改用户的 `traecli.toml`。仅应在可信的本地环境执行可信 Skill。Linux / macOS 等非 Windows 平台仍使用原本的沙箱模式。

Task 必须让 CLI 生成非空的最终消息，Worker 会将其保存为 Markdown 产物，并作为直接下游 Task 的文本上下文。下载时，Task 输出命名为 `<任务名> - 输出.md`，Workflow 最终输出命名为 `最终结果.md`。这个文件由 Worker 保存，不代表 Agent 获得了工作目录写入权限。当前尚无结构化输出 Schema 校验。

| 需要的能力 | Skill / Agent 需要配合的内容 |
| --- | --- |
| 基本执行与最终回答 | TRAE 能加载 Skill，并生成非空最终消息；无需声明阶段。 |
| 预先展示任务 | Workflow Task 定义。 |
| 实时子步骤 | Agent 可选调用事件工具；原始 CLI 日志自动保存。 |
| 人工确认 | Workflow 独立 approval Task，不依赖 Agent。 |
| 文件产物下载 | 文件已存在于工作目录内，再调用 `artifact` 登记；单文件不超过 50 MiB。 |

事件工具的命令前缀和调用说明由平台注入提示词，不要求每个 Skill 重复编写；但 Agent 必须实际调用工具，上报进度才会生效。事件工具通过 HTTP 访问 Web 服务，需要保证 Agent 执行环境可访问配置的事件端点。

## 可选 Agent 进度上报

Skill 内部步骤仍由 Agent 自主执行，平台不会根据自然语言臆测步骤。每次 Task 调用都会获得独立的 Task Run 上下文，事件和 Artifact 会关联到当前 Task。

Agent 可以在真实阶段开始 / 完成时调用：

~~~bash
python "<event-helper-path>" step-start --id analyze --name "分析输入"
python "<event-helper-path>" step-complete --id analyze --output-json '{"files": 3}'
python "<event-helper-path>" log --step-id analyze --message "已完成入口梳理"
python "<event-helper-path>" artifact --path "report.md"
~~~

也支持 step-fail 和 --parent 子步骤关系。未上报的阶段不会被伪造；没有使用上报协议的 Skill 仍可运行，页面会显示 Workflow Task、CLI 原始输出和最终产物。


## 冒烟测试

先把仓库 `.trae/skills/` 下的三个冒烟 Skill 目录完整复制到运行账号的 `~/.trae/skills/` 下，包括脚本和样例文件。启动 Web 和 Worker，在编辑器中选择对应 Skill，保存后点击「运行」。

- **单次调用**：添加一个使用 `kestra-smoke` 的 Skill Task，Prompt 填「按 Skill 说明读取样例」。检查最终输出是否与该 Skill 的 `expected.txt` 内容一致。
- **子步骤上报**：添加一个使用 `kestra-multistage-smoke` 的 Skill Task，Prompt 填「运行样例脚本」。最终输出应为 `KESTRA_MULTISTAGE_SMOKE_OK: 3 items`。另在执行详情的「流程」中检查 `read`、`validate`、`summarize` 三个子步骤均为成功，才能确认事件上报通过。
- **人工确认**：在编辑器中依次添加「草案」Skill Task、「确认草案」人工确认节点和「最终稿」Skill Task。两个 Skill Task 均选择 `kestra-approval-smoke`，按下方示例填写 Prompt 并核对依赖关系。

~~~json
[
  {"id":"draft","name":"草案","skill":"kestra-approval-smoke","prompt":"生成通知草案"},
  {"id":"review","name":"确认草案","type":"approval","depends_on":["draft"]},
  {"id":"final","name":"最终稿","skill":"kestra-approval-smoke","prompt":"根据确认结果输出最终通知","depends_on":["review"]}
]
~~~

测试确认通过和退回修改两条路径。退回后应重新执行草案节点并生成新的 Attempt，原始产物保留；通过后才启动最终稿节点。

## 配置与数据

- 不需要 KESTRA_LITE_REPO 或 KESTRA_LITE_WIKI_API。
仓库根目录自带 `kestra-lite.toml`。从仓库根目录启动 Web 即可使用默认配置，每次运行的工作区位于数据目录下的 `workspaces/`，默认是 `.kestra-lite/workspaces/`。修改 `KESTRA_LITE_DATA` 时，默认工作区也随之移动。

如需单独存放工作区，在 `kestra-lite.toml` 的 `[workspace]` 中取消 `root` 行的注释并填写路径。相对路径以配置文件所在目录为基准。Web 在根目录下为每次执行创建子目录，Worker 以该子目录启动 CLI。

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

当前版本是单机 MVP：一个本地 Worker、SQLite、TRAE CLI Adapter。Workflow 支持静态依赖 DAG 和顺序调度，但不支持并行 Task、条件分支、循环、子 Workflow、多 Worker、定时触发或其他 Agent CLI Adapter。人工确认由独立 Approval Task 控制。

当前已支持任务级重试；后续可扩展更多 Agent Adapter，只有真实场景需要时，再考虑并行调度与条件分支。
