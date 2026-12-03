# Kestra Lite

Kestra Lite 是一个在本机编排 TRAE Skill 的轻量 Web 工作台。通过 Workflow 定义任务依赖、人工确认和多轮交互，查看执行进度、日志及产物。Agent 通信统一使用 ACP v1，不需要额外的模型 API 服务。

```text
Web UI → SQLite / Worker → TRAE ACP → Skill
                 ↓
        状态 / 人工确认 / 产物
```

当前自动化测试使用模拟 ACP Agent；真实 TRAE 的启动参数、权限隔离、会话恢复和 Skill 执行仍需实机验证。请先在隔离环境测试。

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

单轮验证不要求 `loadSession`；多轮验证需要跨进程恢复原 Session。输出 `passed` 表示对应文本测试通过，不代表真实 Skill 或沙箱已验证。如果只使用普通 Skill，可先执行 single 模式。使用多轮交互前须通过 interactive 模式。探针默认请求 workspace-write；可指定 `--sandbox read-only`、`--permission-mode auto` 测试对应配置。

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
| 单轮执行 | 一个 ACP Session、一次 Prompt；完成后释放下游 |
| 多轮交互 | 同一 Task Run 和 Session 多轮执行；等待用户期间关闭 Agent、释放 Worker |
| 人工确认 | 独立 Approval Task，不启动 Agent；确认后继续，退回则重跑相关上游 |

### 节点之间的人工确认

安装 [kestra-approval-smoke](examples/skills/kestra-approval-smoke)，创建三个节点：

| 节点 | 类型 | 配置 | 依赖 |
| --- | --- | --- | --- |
| 草案 | Skill Task | 生成通知草案 | 无 |
| 确认 | 人工确认 | 检查时间及地点 | 草案 |
| 最终稿 | Skill Task | 根据确认结果输出最终通知 | 确认 |

确认意见可留空；退回时填写修改要求。每次尝试的结果及产物可追溯。

### Skill 内部多轮交互

安装 [kestra-interaction-smoke](examples/skills/kestra-interaction-smoke)，创建一个 Skill Task，选择「多轮交互」，输出文件分别填写 draft.md 和 final.md。运行后确认第 1 轮已生成 draft.md 且等待回复，没有 final.md；提交修改或确认意见后原 Task 继续。明确确认后应生成包含 KESTRA_INTERACTION_OK 的 final.md。

多轮模式必须支持 ACP session/load。等待时不保留 Agent 进程，回复后加载原会话；失败不创建替代会话。两类人工确认不等同于工具权限授权。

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

message 是 Skill 所要求的业务正文，保持原格式；不改变交付文件。普通任务允许 completed / failed，多轮另允许 awaiting_input。只有 completed 才视为业务成功；JSON 以外的文字、代码围栏、in_progress 等无效终态均失败。外层封装由平台提示词要求，不需要改写外部 Skill 的业务流程，但若 Skill 明确要求最终响应格式与之冲突，应调整其措辞。

### 工作目录、产物和进度

- Workspace（KESTRA_WORKSPACE）：业务文档和交付文件。输出文件配置使用相对路径，文件名可包含通配符，如 reports/*.pdf；不要求必须匹配文件。
- Scratch（KESTRA_SCRATCH）：独立临时资源目录，Git clone、源码副本、下载放在这里。等待和重试期间保留，删除 Execution 时清理。
- 最终 message 自动归档为 Markdown；直接下游收到文本及归档文件引用。新增或变更的匹配文件会被归档，非取消的失败也尽力保留匹配产物；单文件最大 50 MiB，UTF-8 Markdown / 文本预览最大 2 MiB。
- 平台在 Prompt 中提供可选事件工具前缀；可调用 step-start、step-complete、step-fail、log 和 artifact。子步骤仅用于展示，不参与调度。可用 [kestra-multistage-smoke](examples/skills/kestra-multistage-smoke) 验证 read、validate、summarize 三个步骤和 KESTRA_MULTISTAGE_SMOKE_OK: 3 items。

## 配置与运行权限

配置文件：[kestra-lite.toml](kestra-lite.toml)。

| 配置 | 默认值 | 用途 |
| --- | --- | --- |
| storage.root | .kestra-lite/ | 数据库及归档 |
| workspace.root | 数据目录下 workspaces/ | 独立工作区根目录 |
| web.base_url | http://127.0.0.1:8765（随附配置） | Agent 事件地址，无配置文件时端口为 8000 |
| KESTRA_ACP_PERMISSION_MODE（环境变量） | default | Worker 的 ACP 权限模式 |

相对目录基于配置文件所在目录；修改端口时同步修改 web.base_url。仅允许 default / auto，read-only 始终使用 default。默认拒绝额外工具授权请求并明确失败；管理员可在 workspace-write 场景显式选择 auto，不支持 bypass_permissions。

ACP 启动请求 --sandbox 和（workspace-write 下）--add-dir；目标 TRAE 版本是否支持及是否真正隔离须单独实测。工作目录不是安全边界，不自动降低权限重试。Web 默认仅绑定本机。

Skill Task 可设置 1–86400 秒单轮超时；未设置时 Prompt 无业务超时，但初始化和退出仍有固定保护时限。人工等待不计入执行时间。

执行详情可取消、重试、查看日志及下载产物；Task 重试复用无影响的成功节点，整次重试从头执行。删除 Workflow 不删除历史执行；删除终态 Execution 清理其托管工作区、Scratch 和产物。

## 故障排查

| 现象 | 检查 |
| --- | --- |
| 一直排队 | Worker 是否已启动，数据目录是否一致 |
| 找不到 Skill | 用户级目录、目录名、运行账号及 SKILL.md |
| ACP 启动失败 | traecli 是否可用、登录、版本及启动参数；运行 single 探针 |
| 权限拒绝 | 核查实际沙箱、Workspace / Scratch 可访问性，不放宽隔离来掩盖失败 |
| 无法恢复 Session | interactive 探针、loadSession 能力及原会话是否存在 |
| 业务结果非法 | 检查 Agent 日志中的最终结果是否符合 JSON 契约；检查 Skill 是否有冲突输出要求 |

## 设计文档

- [平台架构与 Workflow 调度](DESIGN.md)
- [ACP Runtime 详细设计及验收](docs/acp-runtime-design.md)
