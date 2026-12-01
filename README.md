# Kestra Lite

**Kestra Lite 是一个面向 Agent / Skill 的轻量工作流编排与执行可视化工作台。**

它不绑定 Git、Wiki 或某个具体业务。用户选择一个已安装的 Skill，填写本次任务和工作目录，Kestra Lite 启动 Agent CLI，记录 Execution、Task Runs、事件、日志和产物。

## 核心概念

| 概念 | 含义 |
| --- | --- |
| Workflow | 一个可复用的 Skill + Agent 运行定义。首次执行时自动登记。 |
| Execution | 一次 Workflow 运行实例，保存输入、状态、时间和最终输出。 |
| Task Run | Agent 主任务，或 Agent 在执行过程中上报的阶段 / 子步骤。 |
| Event | 状态变化、日志、Agent 输出和产物登记等执行事件。 |
| Artifact | Agent 生成并登记的文件，以及最终响应。 |
| Worker | 从队列领取 Execution，调用 Agent Adapter 并回写执行结果。 |

## 当前能力

- 通过 Web 创建 Skill Execution。
- 每次运行单独指定工作目录，不绑定固定仓库。
- TRAE CLI 2.0 Adapter：使用非交互式 traecli exec --json。
- 捕获 CLI JSONL 输出流，作为原始 Agent 事件保存，不猜测或依赖未公开的事件字段。
- 通过进度上报协议记录 Skill 内部阶段、父子步骤、输入输出摘要和日志。
- 登记工作目录内的产物，并在 Web 中查看和下载。
- SQLite 持久化 Workflow、Execution、Task Run、Event 和 Artifact。
- Worker 单实例锁、失败状态和整次 Execution 重试。
- 执行详情轮询更新状态、步骤和事件流。

## 本地启动

需要 Python 3.10 或更新版本，以及已安装并登录的 TRAE CLI 2.0。

~~~powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn orchestrator.api.web:app --host 127.0.0.1 --port 8000
~~~

在另一个终端启动 Worker：

~~~powershell
.\.venv\Scripts\python.exe -m orchestrator.worker
~~~

Linux / macOS 将 Python 路径替换为 .venv/bin/python。

打开 http://127.0.0.1:8000，填写：

1. Skill 名称：例如 code-review、llm-wiki。Skill 必须已安装在 TRAE CLI 可访问的 Skill 目录中。
2. 本次任务：告诉 Skill 这一次具体要完成什么。
3. 工作目录：Agent 本次运行时使用的目录；不要求它是 Git 仓库。

## Skill 步骤上报

Skill 内部步骤是 Agent 动态执行的，平台不会根据自然语言内容臆测步骤。

Kestra Lite 会在调用 Agent 时注入一个本地事件工具路径。Agent 可以在真实阶段开始 / 完成时调用：

~~~bash
python "<event-helper-path>" step-start --id analyze --name "分析输入"
python "<event-helper-path>" step-complete --id analyze --output-json '{"files": 3}'
python "<event-helper-path>" log --step-id analyze --message "已完成入口梳理"
python "<event-helper-path>" artifact --path "report.md"
~~~

也支持 step-fail 和 --parent 子步骤关系。Agent 没有上报的阶段不会被伪造；未使用上报协议的 Skill 仍可运行，但页面只显示 Agent 主任务、CLI 原始输出和最终产物。

## 配置与数据

- 不需要 KESTRA_LITE_REPO 或 KESTRA_LITE_WIKI_API。
- KESTRA_LITE_DATA 可选，用于指定 SQLite 和产物存储目录；默认是当前目录下的 .kestra-lite/。
- KESTRA_LITE_BASE_URL 可选，只有 Web 与 Worker 之间不能通过默认的 http://127.0.0.1:8000 通信时才需要设置。
- TRAE CLI 的模型、登录、沙箱和审批行为遵循 CLI 自身配置；Kestra Lite 不在当前版本中覆盖这些策略。

## 项目结构

~~~text
kestra-lite/
├── src/
│   └── orchestrator/
│       ├── adapters/
│       │   └── agents/       # Agent Runtime Adapter
│       ├── api/              # Web 与 Agent event API
│       ├── storage/          # Workflow / Execution / TaskRun 持久化
│       ├── ui/               # 执行工作台
│       ├── event_cli.py      # Skill 进度上报工具
│       └── worker.py         # 执行 Worker
├── tests/
└── .github/workflows/        # 自动化测试
~~~

## 当前边界

当前版本是单机 MVP：一个本地 Worker、SQLite、TRAE CLI Adapter。Workflow 以 Skill 调用为入口，Agent 通过事件协议上报动态阶段；当前还没有声明式 DAG 编辑器、并行调度、多 Worker、外部触发器或其他 Agent CLI Adapter。

后续应在真实使用场景出现后，再逐步加入显式任务依赖、分支 / 并行、取消 / 暂停、Codex / Claude Adapter 等能力。
