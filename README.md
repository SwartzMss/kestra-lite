# Kestra Lite

> ACP 实验分支：Skill Task 统一使用 TRAE ACP v1，交互任务依赖跨进程 session/load。真实 TRAE 权限隔离及 Session 恢复仍待验证，请仅在隔离测试环境使用。ACP 是唯一 Agent 通信协议。详见 [ACP 改造设计](docs/acp-runtime-design.md)。

Kestra Lite 是一个在本机编排和运行 TRAE Skill 的 Web 工作台。你可以把「生成草案 → 人工确认 → 生成最终稿」保存成一个 Workflow，之后每次点「运行」就会创建一次独立的执行（Execution），可以查看进度、退回修改和下载结果。

## 跑通第一个 Workflow

准备 Python 3.10 或更高版本，以及已安装并登录的 TRAE CLI 2.0。下面的命令都从仓库根目录执行。Web 和 Worker 使用同一个操作系统账号，Worker 所在终端应能找到 `traecli`。

### 1. 安装一个示例 Skill

把仓库中的 [examples/skills/kestra-smoke](examples/skills/kestra-smoke) **整个目录**复制到运行账号的 `~/.trae/skills/` 下。复制后应能看到 `~/.trae/skills/kestra-smoke/SKILL.md` 和同目录的 `expected.txt`。Windows 下的 `~` 指当前用户的主目录。

### 2. 启动 Web 和 Worker

**Windows PowerShell**，第一个终端安装依赖并启动 Web：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m uvicorn orchestrator.api.web:app --host 127.0.0.1 --port 8765
```

在第二个终端启动 Worker：

```powershell
.\.venv\Scripts\python.exe -m orchestrator.worker
```

**Linux / macOS**，第一个终端执行：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/python -m uvicorn orchestrator.api.web:app --host 127.0.0.1 --port 8765
```

第二个终端执行：

```bash
.venv/bin/python -m orchestrator.worker
```

### 3. 创建、运行、查看结果

1. 打开 [Workflows](http://127.0.0.1:8765/workflows)，点击右上角「创建 Workflow」，填写名称。
2. 点击「＋ Skill Task」，选择 `kestra-smoke`，Prompt 填「按 Skill 说明读取样例并返回结果」。如果刚安装的 Skill 没出现，刷新页面。
3. 点击「保存」，回到列表后点击「运行」。系统自动分配工作区并打开执行详情。
4. 执行成功后，在「产物」中下载 `最终结果.md`。内容应为 `KESTRA_TRAE_SMOKE_OK`。如果执行一直停在「排队中」，先检查第二个终端的 Worker 是否已启动。

## 在两个任务之间加入人工确认

将仓库中的 [kestra-approval-smoke](examples/skills/kestra-approval-smoke) 按上述方式安装到用户级目录，新建一个 Workflow，在编辑器中依次添加三个节点：

| 节点 | 类型 | 配置 | 前置依赖 |
| --- | --- | --- | --- |
| 草案 | Skill Task | 选择 `kestra-approval-smoke`，Prompt 填「生成通知草案」 | 无 |
| 确认草案 | 人工确认 | 确认消息填「请检查草案中的活动时间和地点」 | 草案 |
| 最终稿 | Skill Task | 选择 `kestra-approval-smoke`，Prompt 填「根据确认结果输出最终通知」 | 确认草案 |

在 Topology 中核对依赖后保存并运行。草案完成时，执行会进入「等待人工确认」。你可以在详情页查看上游结果，再选择：

- **确认并继续**：意见可留空。最终稿节点会收到草案和确认意见。
- **退回上游任务修改**：填写具体修改要求，例如「补上活动开始时间」。Worker 会把上一版草案和意见交给上游 Skill 重跑，之后再次等待确认。各次尝试的产物均可追溯。

每个 Workflow 支持 1–20 个节点。普通 Skill Task 对应一个 ACP Session 和一次 Prompt，可设置 1–86400 秒超时。人工确认节点直接依赖一个 Skill Task，等待人工决定期间没有超时限制。当前由单个 Worker 按依赖顺序串行执行，可以在 Workflows 列表中编辑已保存的流程，改动适用于之后新建的执行。

## 接入自己的 Skill

Kestra Lite 只发现运行账号的用户级 Skill，按以下顺序查找，同名时使用排在最前的位置：

1. `~/.trae-cn/skills/<name>/SKILL.md`
2. `~/.trae/skills/<name>/SKILL.md`
3. `~/.agents/skills/<name>/SKILL.md`

`SKILL.md` 使用 UTF-8。安装目录名以字母或数字开头，可包含字母、数字、点、下划线和连字符，最长 80 个字符。Skill 用到的解释器、命令和依赖需要在 Worker 环境中准备好。

**脚本和资源随 Skill 安装，任务输出写入工作区。** Worker 将选中的 `SKILL.md` 绝对路径放入 ACP Prompt。例如，Skill 的 `scripts/collect.py` 可以按自身位置读取随附样例，再把 `report.csv` 写到当前工作目录。同一次 Execution 的节点、审批恢复和重试都使用这个工作区；再次点击「运行」会创建新的空目录。

新建 Execution 同时分配独立的 `scratch/run-*`（位于数据目录下，与工作区分离）。平台在首轮和用户回复后恢复时注入目录约定和环境变量 `KESTRA_WORKSPACE`、`KESTRA_SCRATCH`。Git clone、源码副本和临时下载放在 Scratch，业务文档及声明产物写入 Workspace；不改变工作目录或系统 TEMP/TMP。Scratch 在等待回复、失败及重试期间保留，删除 Execution 时独立清理，失败在下次启动重试。已有执行记录不迁移临时文件或自动分配新 Scratch。ACP 请求执行指定的沙箱权限，不自动扩大 Windows 权限；workspace-write 请求添加 Scratch 可写目录。实际 ACP 参数支持和隔离效果尚需实机验证，失败时不回退到无沙箱模式。

| 想得到的结果 | Skill 如何配合 |
| --- | --- |
| 自动保存最终文本 | 返回 status=completed 和非空 message（平台提示词统一要求，Skill 无需自行拼装）。Worker 自动归档为 `<任务名> - 输出.md`，整次执行另有 `最终结果.md`。直接下游节点会收到上游文本和归档文件引用。 |
| 下载 Excel、图片等文件 | 在 Skill Task 的「输出文件」中每行填一个相对路径或文件名模式，如 `*.xlsx`、`reports/*.pdf`。Worker 在任务成功返回正文后归档本任务新增或内容有变化的匹配文件；同一路径匹配多条规则只收集一次。目录名需明确，文件名支持通配符。没有匹配文件时正常继续，单文件上限为 50 MiB。 |
| 在「流程」中显示 Skill 内部进度 | 使用同一事件工具调用 `step-start`、`step-complete` 或 `step-fail`。普通 Skill 不需要主动上报进度，由平台提示词要求最终结果契约。 |

归档文件可在「产物」页下载。UTF-8 编码、大小不超过 2 MiB 的 Markdown 和纯文本还可在产物页或待回复面板直接预览。依赖该任务的节点也会收到归档引用。已有 Skill 直接向工作区写文件即可。需要在任务运行中主动登记时，仍可调用平台注入的事件工具 `artifact --path report.csv`。同一次任务尝试中，主动上报和自动收集遇到路径、内容都相同的文件时，共用一个产物。若上报后内容发生变化，最终归档会保留更新后的文件，两份内容均可下载。

要检验进度上报，安装并运行 [kestra-multistage-smoke](examples/skills/kestra-multistage-smoke)，Prompt 填「运行样例脚本」。最终消息应为 `KESTRA_MULTISTAGE_SMOKE_OK: 3 items`，同时在「流程」中应看到 `read`、`validate`、`summarize` 三个子步骤均成功。

## 实验功能：Skill 多轮交互

本实验分支在 Skill Task 的「执行模式」中新增「多轮交互（实验）」。普通任务保持单轮执行；所有 ACP Skill Task 都必须返回单个 status/message JSON。普通任务不允许 awaiting_input，只有 completed 才成功。输出文件匹配规则仍为可选归档规则，不代表必需交付物。已有 Workflow 无需修改定义。

1. 安装 [kestra-interaction-smoke](examples/skills/kestra-interaction-smoke) 到用户级 Skill 目录。
2. 创建只包含一个 Skill Task 的 Workflow，选择该 Skill，开启多轮交互，输出文件填入 `draft.md` 和 `final.md`（各占一行）。无需额外 Approval Task。
3. 运行后应在概览显示第 1 轮 Skill 请求，并可预览含有 `KESTRA_INTERACTION_DRAFT` 的草稿。此时产物中还没有 `final.md`。填写确认或修改意见并提交。若 Skill 再次提问，继续回复。
4. 确认后，同一个 Task Run 应变为成功。在「产物」页预览或下载 `final.md`，核对正文包含 `KESTRA_INTERACTION_OK`。

所有 Skill 最终结果必须是单个合法 JSON 对象，in_progress 不是有效终态；无法确认业务结果则失败，仅 completed 放行下游。

交互限制：ACP initialize 必须声明 loadSession；等待人工时关闭 Agent 并释放 Worker，恢复时启动新进程并加载原 Session，历史重放不作为本轮输出。真实跨进程恢复与权限隔离尚需验证。非 ACP 等待会话不支持恢复，请重新执行。失败保留已归档文件；超时按每轮计算，人工等待不计入执行时间。

## 配置与运行记录

从仓库根目录启动即可使用随附的 [kestra-lite.toml](kestra-lite.toml)。以下设置按需修改。两个目录设置的相对路径均以配置文件所在目录为基准。

| 设置 | 默认值 | 用途 |
| --- | --- | --- |
| `[storage].root` | `.kestra-lite/` | 存放 SQLite 数据库和归档产物。Web 与 Worker 应指向同一个数据目录。 |
| `[workspace].root` | 数据目录下的 `workspaces/` | 自定义每次执行的工作区根目录。取消配置文件中 `root` 行的注释即可设置，相对路径以配置文件所在目录为基准。 |
| `[web].base_url` | `http://127.0.0.1:8765` | Worker 为 Agent 生成事件上报地址时使用。调整 Web 启动端口时同步设置。未提供配置文件时默认使用端口 8000。 |

升级时，如果之前通过环境变量指定了自定义数据目录或 Web 地址，请将原值填到对应的 TOML 配置项，再重启 Web 和 Worker。

在 Workflows 列表点击「删除」并确认后，该 Workflow 会从列表移除，已有执行仍可继续，历史记录和产物仍可查看。

在「执行记录」中可以查看状态、取消执行或重试失败任务。任务级重试会复用不受影响的成功结果；整次重试会从头执行。删除已结束的执行会分别清理该次的工作区、临时资源和归档产物。

**运行权限**：默认 ACP permission-mode=default，额外工具授权请求拒绝并明确报错。经运行环境管理员明确选择，可设置 KESTRA_ACP_PERMISSION_MODE=auto（仅 workspace-write，read-only 仍为 default）；不支持 bypass_permissions。ACP 是否真正执行 --sandbox/--add-dir 必须实测，建议隔离环境试运行。独立 Approval 与 Skill 业务回复不代表工具权限授权。

调度规则、状态转换、重试和恢复机制见 [设计文档](DESIGN.md)。
