# Agent Task PoC

这个示例验证 Agent Task 能否在一个 TRAE ACP Session 中按需选择并依次调用多个 Skill。

## 安装三个示例 Skill

将 `skills/` 下的三个 Skill 目录分别复制到当前运行账号的 `~/.trae/skills/`：

- `poc-repo-survey`
- `poc-architecture-analysis`
- `poc-final-report`

Windows PowerShell 示例（在仓库根目录执行）：

```powershell
$target = Join-Path $HOME ".trae\skills"
New-Item -ItemType Directory -Force $target | Out-Null
Copy-Item -Recurse "examples\agent-task-poc\skills\poc-repo-survey" $target
Copy-Item -Recurse "examples\agent-task-poc\skills\poc-architecture-analysis" $target
Copy-Item -Recurse "examples\agent-task-poc\skills\poc-final-report" $target
```

Linux / macOS：

```bash
mkdir -p ~/.trae/skills
cp -R examples/agent-task-poc/skills/poc-repo-survey ~/.trae/skills/
cp -R examples/agent-task-poc/skills/poc-architecture-analysis ~/.trae/skills/
cp -R examples/agent-task-poc/skills/poc-final-report ~/.trae/skills/
```

重启 Web 进程后，Skill 列表会重新扫描。

## 创建 Workflow

1. 打开 Workflows，创建一个 Workflow。
2. 添加一个 Agent Task。
3. 在“允许 Agent 调用的 Skill”中选择上面三个 Skill。
4. Prompt 使用 `workflow.json` 中的任务目标。
5. 输出文件填写 `poc/*.md`。
6. 选择新建工作区并运行。

预期结果：

- 执行轨迹出现三个独立的 Skill 调用节点。
- 三个调用按实际发生顺序显示状态和耗时。
- 最终产物包含 `poc/01-repo-survey.md`、`poc/02-architecture.md` 和 `poc/agent-result.md`。

平台 Registry 只会列出并加载本 Agent Task 配置的 Skill；首次执行时会将完整 Skill 目录快照到 Workspace 的 `.kestra/skill-snapshots/`，后续 ACP 恢复继续使用同一版本。Skill 之间共享当前 Task 的 Workspace 和同一个 TRAE ACP Session；Workflow 本身仍由平台调度。该白名单不是 OS 级隔离，不能限制 ACP 工具直接访问其权限范围内的其他文件。
