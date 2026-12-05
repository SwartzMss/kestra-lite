# Kestra Lite

Kestra Lite 是一个在本机编排 TRAE Skill 和 Agent Task 的轻量 Web 工作台。通过 Workflow 定义任务依赖、人工确认和多轮交互，查看执行进度、日志及产物。Agent 通信统一使用 ACP v1，不需要额外的模型 API 服务。

```text
Web UI → SQLite / Worker → TRAE ACP → Skill / Agent Task
                                  ↓
                             Skill Registry
                 ↓
        状态 / 人工确认 / 调用轨迹 / 产物
```

已有使用者报告真实 TRAE + lp-component-docs 的收集、人工确认、跨进程 Session 恢复、设计文档生成及归档端到端通过。此结果针对其实机配置；当前分支的收紧实现仍需复测。Windows 受限 Job Object 环境下的进程树清理稳定性、实际沙箱隔离仍未验收。请仅在可信内部隔离环境运行。

## 快速开始

需要 Python 3.10+、已安装并登录且支持 ACP 的 TRAE CLI 2.0。Web 与 Worker 使用同一个操作系统账号，从仓库根目录运行；终端应能找到 `traecli`。

### 1. 安装依赖并验证 ACP

Windows PowerShell：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe scripts/acp_probe.py --mode single
.\.venv\Scripts\python.exe scripts/acp_probe.py --mode interactive
```

Linux / macOS：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/python scripts/acp_probe.py --mode single
.venv/bin/python scripts/acp_probe.py --mode interactive
```

single 探针仅用于诊断单次 ACP Prompt；Kestra Lite 的 Skill Task 统一采用多轮交互，必须通过 interactive 探针验证跨进程恢复原 Session。输出 `passed` 仅表示本机对应文本测试通过，不代表本机真实 Skill 或沙箱已验证。探针默认请求 workspace-write；权限模式默认取 KESTRA_ACP_PERMISSION_MODE 或 bypass_permissions；可指定 `--sandbox read-only`、`--permission-mode default` 或 `--permission-mode auto` 测试对应配置。

### 2. 安装示例 Skill

将 [kestra-smoke](examples/skills/kestra-smoke) 整个目录复制到运行账号的 `~/.trae/skills/`，确保其中包含 SKILL.md 和 expected.txt。Windows 的 ~ 指当前用户主目录。

### 3. 启动 Web 和 Worker

Windows PowerShell，分别在两个终端执行：

```powershell
.\.venv\Scripts\python.exe -m uvicorn orchestrator.api.web:app --host 127.0.0.1 --port 8765
```

```powershell
.\.venv\Scripts\python.exe -m orchestrator.worker
```

Linux / macOS：

```bash
.venv/bin/python -m uvicorn orchestrator.api.web:app --host 127.0.0.1 --port 8765
```

```bash
.venv/bin/python -m orchestrator.worker
```

### 4. 运行第一个 Workflow

打开 [Workflows](http://127.0.0.1:8765/workflows)，创建 Workflow，添加 Skill Task，选择 kestra-smoke，Prompt 填「按 Skill 说明读取样例并返回结果」。保存后点击运行。成功时最终结果文件正文应为 `KESTRA_TRAE_SMOKE_OK`。

## Workflow

Workflow 支持 1–20 个节点，通过依赖关系组织 Task；当前单 Worker 串行调度。

| 类型 | 行为 |
| --- | --- |
| Skill Task | 指定一个 Skill 执行；统一采用多轮交互，同一 Task Run 和 Session 可跨轮恢复 |
| Agent Task | 在同一个 TRAE ACP Session 中自主选择并调用配置白名单内的多个 Skill；调用轨迹作为子 Task Run 展示 |
| 人工确认 | 独立 Approval Task，不启动 Agent；确认后继续，退回则重跑相关上游 |

### Agent Task：自主调用多个 Skill

Agent Task 与指定 Skill 的 Skill Task 并存。创建 Agent Task 时选择允许调用的 Skill 白名单，Agent 在同一个 TRAE ACP Session 中根据任务目标决定调用顺序；多个 Skill 通过当前 Workspace 文件共享中间结果。

Skill 调用会显示在执行轨迹中。当前 PoC 使用平台 CLI helper 和执行级 Skill Snapshot 加载资源，不依赖未验证的 MCP Server 注入能力。白名单仅约束 Registry helper，不构成 ACP 工具或操作系统级隔离；详见 [架构与验收说明](docs/agent-task-poc.md#授权边界)。

- [Agent Task 架构与验收说明](docs/agent-task-poc.md)
- [三个 Skill 的安装和运行示例](examples/agent-task-poc/README.md)

### 节点之间的人工确认

安装 [kestra-approval-smoke](examples/skills/kestra-approval-smoke)，创建三个节点：

| 节点 | 类型 | 配置 | 依赖 |
| --- | --- | --- | --- |
| 草案 | Skill Task | 生成通知草案 | 无 |
| 确认 | 人工确认 | 检查时间及地点 | 草案 |
| 最终稿 | Skill Task | 根据确认结果输出最终通知 | 确认 |

确认意见可留空；退回时填写修改要求。等待人工确认或 Skill 回复时，概览仅提供中间产物预览（不支持的格式仅显示文件名）；下载统一在产物页。每次尝试的结果及产物可追溯。

### Skill 内部多轮交互

安装 [kestra-interaction-smoke](examples/skills/kestra-interaction-smoke)，创建一个 Skill Task，输出文件分别填写 draft.md 和 final.md（Skill Task 默认且固定采用多轮交互）。运行后确认第 1 轮已生成 draft.md 且等待回复，没有 final.md；提交修改或确认意见后原 Task 继续。明确确认后应生成包含 KESTRA_INTERACTION_OK 的 final.md。

多轮模式必须支持 ACP session/load。等待时不保留 Agent 进程，回复后加载原会话；失败不创建替代会话。两类人工确认不等同于工具权限授权。

## Skill Lab：导入、检查和优化外部 Skill

通过侧边栏的 **Skill Lab** 可以导入外部 Skill ZIP 包，在独立会话中完成检查和适配：

1. 支持单 Skill ZIP（一个 `SKILL.md`）和多 Skill Suite ZIP（多个 `SKILL.md`）。Suite 作为一个会话导入，保留完整目录结构、子 Skill 和共享资源。
2. 平台创建只读 `original` 和独立 `working` 副本，并对 Suite 中的每个 Skill 分别执行静态检查。
3. 使用 TRAE ACP 对单个 Skill 执行只读 I/O 契约 AI Review，仅检查文件 Inputs 的实际消费、Outputs 的实际生成及上下游文件交接；不评价 Skill 的通用质量。Suite 中每个 Skill 的 Review 状态和结果独立保存。
4. 根据选中 Skill 的 Review 结果生成 Optimizer 修改提案，页面展示文件级 Diff。分析快照和修改路径均限定在当前 Skill 内；嵌套的其他 Skill 会从当前 Skill 的分析范围中排除。
5. 用户确认后，仅将提案应用到选中 Skill 的目录范围，并重新执行静态检查；其他 Skill 子树和原始导入包保持不变。位于选中 Skill 根目录之外的共享资源不纳入本次审查和修改。
6. 导出新的 ZIP。Suite 导出时保留整个套件的目录结构，单 Skill 导出行为保持不变。

ZIP 导入限制：压缩包最大 20 MiB；最多 500 个条目；解压总量最大 10 MiB；单文件最大 1 MiB。拒绝绝对路径、路径穿越、符号链接、特殊文件、重复路径和异常压缩率。`.git`、`__MACOSX`、`.venv`、`venv`、`node_modules` 等依赖或系统目录不会导入。目标 Skill 的脚本不会在检查或优化过程中执行。

ZIP 解压、静态检查、Diff 和导出均在本地完成。AI Review 和优化提案需要已安装并登录的 TRAE CLI，以及当前配置的模型运行环境。Optimizer 使用只读 ACP 会话生成文本文件修改提案；文件写入由平台在用户确认后完成，不会自动执行目标 Skill。

会话保留策略：有效会话不会按时间或数量自动过期，避免平台擅自删除尚未导出的内容。可在会话详情页主动删除；删除会同时清理原始包、工作副本、导出 ZIP 和该会话的 AI Review 历史。AI Review 或 Optimizer 仍在运行时禁止删除。进程异常中断的删除会通过暂存目录在下次启动时继续清理。

Skill Lab 首页实时统计当前会话数和文件大小，并展示累计回收空间、待清理空间及最近清理记录。会话详情页按原始副本、工作副本、导出 ZIP 和 AI Review 临时文件展示空间明细。清理记录仅保留会话标识、Skill 名称、来源文件名、创建/清理时间和回收字节数，不保留已删除的 Skill 内容。

## 适配现有 Skill

仓库提供 [kestra-skill-optimizer](examples/skills/kestra-skill-optimizer)，用于检查并适配现有 Skill，使其符合 Kestra Lite 的执行约定。将整个目录复制到运行账号的用户级 Skill 目录后，即可通过 Agent 调用它来优化其他 Skill。

使用时明确指定目标 Skill 名称或目录。优化器会先检查原有用途、SKILL.md、脚本和引用资源，再按需补充 `metadata.kestra_lite` 文件输入输出声明；不会强制所有 Skill 声明 I/O，也不会擅自改变原 Skill 的业务逻辑。修改后会进行静态自检；实际运行验证仍需单独执行。

## 接入自己的 Skill

用户级 Skill 搜索顺序（同名取首个）：

1. `~/.trae-cn/skills/<name>/SKILL.md`
2. `~/.trae/skills/<name>/SKILL.md`
3. `~/.agents/skills/<name>/SKILL.md`

SKILL.md 使用 UTF-8；目录名以字母或数字开头，允许字母、数字、点、下划线及连字符，最长 80 字符。脚本及依赖由运行环境准备。平台向 Agent 提供明确的 SKILL.md 路径，资源相对该文件解析。

### 业务结果

平台在每轮 Prompt 中统一要求外层 JSON，例如：

```json
{"status":"completed","message":"实际业务结果"}
```

message 是 Skill 所要求的业务正文，保持原格式；不改变交付文件。普通任务允许 completed / failed，多轮另允许 awaiting_input。只有 completed 才视为业务成功。结果可以是裸 JSON，也可以在自然语言摘要或确认卡之后，以唯一一个位于回复末尾的 `json` 代码围栏封装（起止行独立，闭合后仅允许空白）。前置正文不得包含其他代码围栏或 JSON 对象；前置 JSON 形态的片段也视为歧义。散文中的裸 JSON、多个结果、非法状态及 in_progress 均失败。平台提示词统一要求外层封装；Skill 仍定义业务正文和交付文件。


### Skill 输入输出声明

Skill 可在 SKILL.md Frontmatter 的 `metadata.kestra_lite` 中声明具名文件输入和输出：

```yaml
---
name: research-collect
description: 收集并整理技术资料
metadata:
  kestra_lite:
    inputs:
      - name: seed
        required: false
    outputs:
      - name: findings
        path: research/findings.json
---
```

消费 Skill 声明同名输入：

```yaml
---
name: report-generate
description: 根据研究资料生成报告
metadata:
  kestra_lite:
    inputs:
      - name: findings
        required: true
    outputs:
      - name: report
        path: output/report.md
---
```

- `inputs[].name` 与上游 `outputs[].name` 按名称匹配；`required` 默认 `true`。
- 输入名称按大小写不敏感规则唯一；输入/输出名称不能使用 Windows 保留设备名或以点结尾，输出路径不能重名、大小写别名或形成文件/目录父子冲突。
- `outputs[].path` 是 Workspace 内的精确相对文件路径，不支持通配符、绝对路径或 `.kestra/` 保留目录。
- 一个前置输出候选会自动绑定；多个候选时在 Workflow 编辑器中选择来源；必需输入没有候选时不能保存 Workflow。可选输入可以不绑定。
- 匹配范围为 DAG 中所有传递前置节点。Approval 只透传其直接上游 Skill 的具名输出；直接审批同一输出生产 Task 的多个并行 Approval 会形成多个候选，必需输入需显式选择，运行时解析为所选审批实际批准的 Task Run 产物。
- 声明的输出文件必须由当前 Task Run 生成并成功归档，否则该 Skill Task 失败。旧的 `output_files` 仍可用于额外归档匹配文件，但不构成必需输出契约。
- 下游启动前，平台按已绑定的 Artifact ID 和内容摘要，将文件复制到 Workspace 的 `.kestra/inputs/task-run-<id>/`；清单位于旁边的 `.kestra/inputs/task-run-<id>.manifest.json`。Agent 通过 `KESTRA_INPUTS` 和 `KESTRA_INPUT_MANIFEST` 读取；输入副本和平台生成的清单均为只读，平台会在每轮结束时校验完整性。
- 执行记录保存实际输入的来源 Task Run、Artifact ID 和摘要。Approval、退回重跑以及成功 Task 复用都按具体产物版本交接，不按文件名寻找“最新文件”。
- 未声明 I/O 的旧 Skill 保持原有文本输出和 Artifact 引用传递方式，不要求修改。

### 工作目录、产物和进度

- Workspace（KESTRA_WORKSPACE）：业务文档和交付文件。输出文件配置使用相对路径，文件名可包含通配符，如 reports/*.pdf；不要求必须匹配文件。平台保留 .kestra/ 目录用于 Task 输入副本和清单，不能作为业务输出目录。
- Scratch（KESTRA_SCRATCH）：独立临时资源目录，Git clone、源码副本、下载放在这里。等待和重试期间保留，删除 Execution 时清理。
- 最终 message 自动归档为 Markdown；直接下游收到文本及归档文件引用。新增或变更的匹配文件会被归档，非取消的失败也尽力保留匹配产物；单文件最大 50 MiB，UTF-8 Markdown / 文本预览最大 2 MiB。
- 平台在每轮 Prompt（包括用户回复后的恢复轮）统一提供目录约定、结果契约及可选事件工具前缀；可调用 step-start、step-complete、step-fail、log 和 artifact。Skill 有明确业务阶段时建议按实际执行上报，恢复后继续上报新阶段，不重复启动已完成阶段；无明确阶段不必拆分。子步骤仅用于展示，不参与调度，不上报也不影响任务成功。可用 [kestra-multistage-smoke](examples/skills/kestra-multistage-smoke) 验证 read、validate、summarize 三个步骤和 KESTRA_MULTISTAGE_SMOKE_OK: 3 items。

## 配置与运行权限

配置文件：[kestra-lite.toml](kestra-lite.toml)。

| 配置 | 默认值 | 用途 |
| --- | --- | --- |
| storage.root | .kestra-lite/ | 数据库及归档 |
| workspace.root | 数据目录下 workspaces/ | 独立工作区根目录 |
| web.base_url | http://127.0.0.1:8765（随附配置） | Agent 事件地址，无配置文件时端口为 8000 |
| KESTRA_ACP_PERMISSION_MODE（环境变量） | bypass_permissions | Worker 的 ACP 权限模式（内部高信任部署） |

相对目录基于配置文件所在目录；修改端口时同步修改 web.base_url。允许 default / auto / bypass_permissions。workspace-write 默认 bypass_permissions；auto 和 bypass_permissions 在当前 Prompt 内自动批准同一 Session 的授权请求（优先 allow_once，其次 allow_always）。没有允许选项时拒绝；default 和 read-only 一律拒绝额外授权并明确失败。read-only 的启动权限模式始终为 default，不受环境变量扩大。

**高信任模式风险：** bypass_permissions 会减少或绕过 Agent 的权限确认，并允许自动批准工具；allow_always 可能产生持续授权。仅用于可信 Skill、可信输入及隔离运行账号，不用于不可信工作流。可设置 KESTRA_ACP_PERMISSION_MODE=default 关闭客户端自动授权。ACP 启动仍请求 --sandbox 和（workspace-write 下）--add-dir；实际限制范围取决于目标 TRAE 及操作系统，不能把 cwd、read-only 参数或权限模式视为已验证的安全边界。不自动移除沙箱参数重试。Web 默认仅绑定本机。

Skill Task 可设置 1–86400 秒单轮超时；未设置时 Prompt 无业务超时，但初始化和退出仍有固定保护时限。人工等待不计入执行时间。

执行详情可取消、重试、查看日志及下载产物；Task 重试复用无影响的成功节点，整次重试从头执行。删除 Workflow 不删除历史执行；删除终态 Execution 清理其托管工作区、Scratch 和产物。

## 故障排查

| 现象 | 检查 |
| --- | --- |
| 一直排队 | Worker 是否已启动，数据目录是否一致 |
| 找不到 Skill | 用户级目录、目录名、运行账号及 SKILL.md |
| ACP 启动失败 | traecli 是否可用、登录、版本及启动参数；运行 interactive 探针验证实际所需的 Session 恢复能力 |
| 权限拒绝 | 核查生效权限模式、授权选项、实际沙箱及 Workspace / Scratch 可访问性；read-only 不自动授权 |
| 无法恢复 Session | interactive 探针、loadSession 能力及原会话是否存在 |
| 业务结果非法 | 检查 Agent 日志中的最终结果是否符合 JSON 契约；检查 Skill 是否有冲突输出要求 |

## 设计文档

- [平台架构与 Workflow 调度](DESIGN.md)
- [ACP Runtime 详细设计及验收](docs/acp-runtime-design.md)
