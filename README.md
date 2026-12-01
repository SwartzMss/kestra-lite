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
- TRAE CLI 2.0 Adapter：使用非交互式 traecli exec --json，并显式指定 read-only 沙箱与 never 审批策略。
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
- 每个 Execution 最多保留最近 10,000 条 Event，避免长时间运行导致 SQLite 事件表无限增长；Artifact 展示所属 Workflow Attempt。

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

也可使用 Phase 1 或 阶段一 这类标题自动识别阶段；正文包含“等待用户确认”或“用户确认后继续”等明确表达时，会识别为确认点。显式 JSON 声明优先。

阶段列表会在 Task 启动前生成到执行详情中。Kestra Lite 会要求 Agent 在阶段开始 / 完成时调用 phase-start / phase-complete。confirm_after 为 true 的阶段完成后，Worker 会停止当前 CLI 进程并进入“等待人工确认”；确认后从已完成阶段继续，退回修改则重新执行当前阶段。

Skill 查找顺序：
- 工作目录：.trae/skills/<name>/SKILL.md、.agents/skills/<name>/SKILL.md、.trae-cn/skills/<name>/SKILL.md。
- Worker 用户目录：~/.trae-cn/skills/<name>/SKILL.md、~/.trae/skills/<name>/SKILL.md、~/.agents/skills/<name>/SKILL.md。

## 配置与数据

- 不需要 KESTRA_LITE_REPO 或 KESTRA_LITE_WIKI_API。
- KESTRA_LITE_DATA 可选，用于指定 SQLite 和产物存储目录；默认是当前目录下的 .kestra-lite/。
- KESTRA_LITE_BASE_URL 可选，只有 Web 与 Worker 之间不能通过默认的 http://127.0.0.1:8000 通信时才需要设置。
- TRAE CLI 的模型和登录配置遵循 CLI 自身配置；Kestra Lite 固定使用 --sandbox read-only 与 --ask-for-approval never，避免执行策略随用户默认配置漂移。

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

后续优先补齐任务级重试和更多 Agent Adapter；只有真实场景需要时，再考虑并行调度与条件分支。
