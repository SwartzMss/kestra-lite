"""Shared Skill prompt and execution directory context."""

def _directory_context(execution):
    workspace = execution.get("workspace")
    scratch = execution.get("scratch_path")
    if not workspace:
        return ""
    context = (
        f"\n\n### 平台执行目录约定\nWorkspace（业务输出根目录）：{workspace}\n"
        "所有声明的输出文件、业务中间文档及交付物必须基于 Workspace 的绝对路径写入。"
        "即使进入源码目录执行命令，也不得改变输出根目录。Artifact 路径相对于 Workspace。"
        "归档文件不得修改。环境变量 KESTRA_WORKSPACE 指向该目录。"
    )
    if scratch:
        context += (
            f"\nScratch（临时资源目录）：{scratch}\n"
            "Git clone、临时下载、源码副本及非交付工具文件放入 Scratch；不要 clone 到 Workspace。"
            "环境变量 KESTRA_SCRATCH 指向该目录。多轮交互及任务重试期间保留所需资源，"
            "不要提前删除或移动 Scratch；最终清理由平台负责。"
            "若实际沙箱禁止写入 Scratch，请明确报告限制，不得自行放宽权限或将源码 clone 到 Workspace。"
        )
    return context

def _build_prompt(execution, helper_command):
    dependency_outputs = execution.get("dependency_outputs", [])
    dependency_sections = []
    remaining_chars = 30000
    # Give every dependency a share of the inline budget; never omit its artifact references.
    for index, item in enumerate(dependency_outputs):
        budget = remaining_chars // (len(dependency_outputs) - index)
        text = str(item.get("text", ""))
        truncated = len(text) > budget
        text = text[:budget]
        dependency_sections.append(
            f"### 上游 Task：{item['name']}（{item['task_id']}）\n{text}"
            + ("\n[上游输出已截断，请按权限读取归档文件]" if truncated else "")
            + "\n" + "\n".join(f"归档文件：{file['name']} -> {file['path']}" for file in item.get("artifacts", []))
        )
        remaining_chars -= len(text)
    dependency_context = "\n\n".join(dependency_sections) or "当前 Task 没有显式上游依赖。"
    skill_path = str(execution.get("skill_path", "")).strip()
    skill_source = (
        f"平台已解析到本次执行使用的 Skill 文件：{skill_path}\n"
        "开始工作前必须先读取这个 SKILL.md，并严格遵循其中的业务流程、约束和内容要求。Skill 所要求的最终正文应放入平台结果对象的 message 字段；平台只规定外层通信格式，不改变业务正文或交付文件。"
        "如果它引用 scripts/、references/ 或其他相对路径资源，必须以该 SKILL.md 所在目录为基准解析。运行脚本时保持本次 Execution 的工作目录，将任务输出写入工作区。"
        "不要只根据 Skill 名称推测其内容，也不要改用其他目录中的同名 Skill。"
        if skill_path else
        "请按 TRAE CLI 当前加载的 Skill 说明执行；如果无法确认 Skill 内容，先明确报告。"
    )
    revision = str(execution.get("revision_feedback", ""))
    revision_context = revision[:30000] + ("\n[上一版输出已截断]" if len(revision) > 30000 else "")
    revision_files = "\n".join(f"归档文件：{file['name']} -> {file['path']}" for file in execution.get("revision_artifacts", []))
    return f"""你正在 Kestra Lite 中执行一个独立 Workflow Task。

Task：{execution.get('task_name', execution['skill_name'])}
Skill：{execution['skill_name']}
{skill_source}
{_directory_context(execution)}
用户任务：
{execution['prompt']}

上游 Task 输出：
{dependency_context}
人工退回修改上下文：
{revision_context or '无'}
{revision_files}

归档文件是已保存的上游结果，仅在现有沙箱权限允许时读取，不修改归档文件。
只完成当前 Task 的目标并返回非空最终结果。工作流调度由平台负责；
{("遵循 Skill 自身的人工确认要求，需要回复时暂停本轮并返回结构化等待状态。" if execution.get("interactive") else "人工确认由平台负责；不要自行等待人工输入。")}不要执行后续 Task。可以按 Skill 需要使用可用工具。
可选的进度和产物登记工具前缀：{helper_command}
- step-start --id <步骤 ID> --name <名称>，可带 --parent 和 --input-json
- step-complete --id <步骤 ID>，可带 --output-json
- step-fail --id <步骤 ID> --error <原因>
- log --message <日志>，可带 --step-id
- artifact --path <工作目录内文件>，可带 --name
这些事件仅用于展示，不参与 Workflow 调度。
"""
