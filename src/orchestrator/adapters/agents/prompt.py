"""Compose per-turn business context and shared platform instructions."""

def _directory_context(execution):
    workspace = execution.get("workspace")
    scratch = execution.get("scratch_path")
    if not workspace:
        return ""
    context = (
        f"\n\n### 平台执行目录约定\nWorkspace（业务输出根目录）：{workspace}\n"
        "所有声明的输出文件、业务中间文档及交付物必须基于 Workspace 的绝对路径写入。"
        "即使进入源码目录执行命令，也不得改变输出根目录。"
        "归档 Artifact 由平台管理，路径由平台提供，不属于 Workspace 输出目录；仅在当前沙箱权限允许时读取，不得修改。"
        "具名输入应优先读取 KESTRA_INPUTS 中的平台副本，不直接操作归档文件。"
        "环境变量 KESTRA_WORKSPACE 指向该目录。"
        "若环境变量 KESTRA_INPUTS 已设置，其中是平台为当前 Task 准备的输入副本；"
        "KESTRA_INPUT_MANIFEST 指向平台生成的输入清单。输入副本和清单均为只读，不得修改或删除；平台会在本轮结束时校验输入文件及清单完整性。"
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

def _initial_context(execution):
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
    if execution.get("task_type") == "agent":
        allowed = execution.get("allowed_skills", [])
        skill_source = (
            "这是一个 Agent Task。你需要根据用户目标自主决定是否调用、调用哪些 Skill 以及调用顺序。"
            "可用 Skill 的名称和简介如下；不要假设列表外的 Skill 可用：\n"
            + "\n".join(f"- {item['name']}：{item.get('description') or '无简介'}" for item in allowed)
            + "\n不要在开始时一次性加载所有 SKILL.md；先根据简介判断，再按需调用 Skill Registry 工具。"
        )
    else:
        skill_path = str(execution.get("skill_path", "")).strip()
        skill_source = (
            f"平台已解析到本次执行使用的 Skill 文件：{skill_path}\n"
            "开始工作前必须先读取这个 SKILL.md，并严格遵循其中的业务流程、约束和内容要求。"
            "如果它引用 scripts/、references/ 或其他相对路径资源，必须以该 SKILL.md 所在目录为基准解析。运行脚本时保持本次 Execution 的工作目录，将任务输出写入工作区。"
            "不要只根据 Skill 名称推测其内容，也不要改用其他目录中的同名 Skill。"
            if skill_path else
            "请按 TRAE CLI 当前加载的 Skill 说明执行；如果无法确认 Skill 内容，先明确报告。"
        )
    revision = str(execution.get("revision_feedback", ""))
    revision_context = revision[:30000] + ("\n[上一版输出已截断]" if len(revision) > 30000 else "")
    revision_files = "\n".join(f"归档文件：{file['name']} -> {file['path']}" for file in execution.get("revision_artifacts", []))
    task_mode = "Agent Task（自主选择 Skill）" if execution.get("task_type") == "agent" else "Skill Task（指定 Skill）"
    return f"""你正在 Kestra Lite 中执行一个独立 Workflow Task。

Task：{execution.get('task_name', execution.get('skill_name', 'Agent Task'))}
执行模式：{task_mode}
{skill_source}
用户任务：
{execution['prompt']}

上游 Task 输出：
{dependency_context}
人工退回修改上下文：
{revision_context or '无'}
{revision_files}

"""


def _resume_context(execution):
    return ("用户对上一轮请求的真实回复：\n" + execution["interaction"]["reply"]
            + "\n在原会话中继续，仅完成当前 Task。")


def _progress_tools(helper_command):
    return f"""\n\n### 可选业务进度与产物登记
可选的进度和产物登记工具前缀：{helper_command}
- step-start --id <步骤 ID> --name <名称>，可带 --parent 和 --input-json
- step-complete --id <步骤 ID>，可带 --output-json
- step-fail --id <步骤 ID> --error <原因>
- log --message <日志>，可带 --step-id
- artifact --path <工作目录内文件>，可带 --name
如果 Skill 定义了明确的业务阶段，建议在实际开始、完成或失败时分别调用 step-start、step-complete 或 step-fail。
恢复会话后继续上报本轮实际执行的新阶段；已经开始但尚未结束的阶段沿用原步骤 ID，不重复启动或上报已完成阶段。
没有明确阶段时无需人为拆分，不虚构阶段。事件工具从当前进程环境读取本轮凭证，不复用历史凭证。
这些事件仅用于展示，不参与 Workflow 调度，也不是任务成功的必要条件。
"""


def _result_contract(execution):
    interactive = execution.get("interactive", False)
    return (
        "\n\n### 平台结果契约（适用于本轮，独立于 Skill 的业务正文）\n"
        "最终回复必须包含唯一一个结果 JSON 对象，字段为 status 和 message。"
        "若 Skill 要求仅输出正文、原样文本、Markdown 或 JSON，将该业务结果作为 message 字符串原样封装；"
        "不改变 Skill 要求的交付文件格式。进度通过工具或事件上报。"
        "如果 Skill 要求先输出摘要或确认卡，可在正文末尾单独放置唯一一个 ```json 围栏，独占起止行，闭合后不得有正文。"
        "没有额外正文时直接返回裸 JSON。前置正文不得包含其他 JSON 对象或代码围栏。"
        'status 仅可为 "completed"、"failed"'
        + (' 或 "awaiting_input"。需要用户回复时返回 awaiting_input。' if interactive
           else '。当前任务不允许内部人工等待；无法继续时返回 failed。')
        + "message 必须为非空字符串。真正完成当前 Skill 后返回 completed；失败返回 failed。"
        "不要输出多个 JSON 对象或以 in_progress 结束本轮，不代替用户确认。"
    )


def _io_contract_context(execution):
    inputs = execution.get("resolved_inputs", [])
    input_definitions = execution.get("skill_inputs", [])
    outputs = execution.get("skill_outputs", [])
    if not inputs and not input_definitions and not outputs:
        return ""
    sections = ["\n\n### 当前 Task 的具名 I/O 契约（每轮适用）"]
    if input_definitions:
        supplied = {item.get("input", item["name"]) for item in inputs}
        sections.append("声明的输入：")
        sections.extend(
            f"- {item['name']}（{'必需' if item.get('required', True) else '可选'}）"
            + ("：已绑定并提供" if item["name"] in supplied else "：未绑定（可选输入）")
            for item in input_definitions
        )
    if inputs:
        sections.append("必须读取的具名输入（优先读取这些文件，不要猜测其他上游文件）：")
        sections.extend(
            f"- {item['name']}：{item.get('target_path') or item.get('path', '')}\n"
            f"  来源：Task {item.get('source_task_id') or item.get('from_task')} / "
            f"Task Run #{item['source_task_run_id']} / Artifact #{item['artifact_id']}"
            + (f"（经节点 {item['from_task']} 确认）"
               if item.get("source_task_id") and item["from_task"] != item["source_task_id"] else "")
            + f"\n  SHA-256：{item['digest']}"
            for item in inputs
        )
        sections.append("输入副本仅供读取，不得修改或删除。")
    if outputs:
        sections.append("必须生成并交付的具名输出（Workspace 相对路径）：")
        sections.extend(f"- {item['name']}：{item['path']}" for item in outputs)
        sections.append(
            "请在本 Task 成功结束前确保每个声明的输出文件都已生成在对应路径；"
            "平台会校验并归档这些文件，再按 Workflow 绑定交给下游 Task。"
        )
    sections.append("不要将业务文件写入平台保留的 .kestra/ 目录。")
    return "\n".join(sections)


def _skill_registry_context(execution, helper_command):
    skills = execution.get("allowed_skills", [])
    if not skills:
        return ""
    return f"""\n\n### Agent Skill Registry（仅 Agent Task 可用）
你可以在当前 TRAE ACP Session 中按需调用以下平台授权的 Skill。所有 Skill 调用共享当前 Workspace 和同一个 ACP Session；前一个 Skill 生成的文件可由后续 Skill 继续读取。
工具命令前缀：{helper_command}
- skill-list：重新查看本 Task 授权的 Skill 名称和简介
- skill-start --id <唯一调用 ID> --name <Skill 名称>：登记一次 Skill 调用，并返回该版本的完整 SKILL.md 与 Skill 目录路径。必须先调用它，不能只凭简介执行 Skill
- skill-resource --name <Skill 名称> --path <相对路径>：读取该 Skill 目录下的 references/、脚本说明或其他文本资源；路径必须相对 Skill 目录
- skill-complete --id <调用 ID> --summary <完成摘要>：Skill 目标完成后登记成功；可附 --output-json '<JSON 对象>'
- skill-fail --id <调用 ID> --error <失败原因>：Skill 无法完成时登记失败
调用约束：
1. 只能调用上面列出的 Skill；不要扫描或调用其他用户目录中的 Skill。
2. 先根据简介和用户目标决定调用顺序，不要为了展示轨迹而调用无关 Skill。
3. 每次调用使用独立且稳定的 ID；skill-start 成功后，严格遵循返回的 SKILL.md。需要引用资源时使用 skill-resource；需要运行 scripts/ 时，以返回的 Skill 目录为基准。
4. Skill 工作完成后必须调用 skill-complete；失败必须调用 skill-fail。不要把“已加载”误报为“已完成”。
5. Skill 之间通过当前 Workspace 文件和同一 Agent 上下文传递中间结果。不要创建新的 Workflow Task，不要启动新的 ACP Session，也不要自行修改 Workflow DAG。
6. Agent Task 声明的具名输出会由平台校验并归档，其他文件按 output_files 规则收集；内部中间文件留在 Workspace。
调用事件用于展示真实发生的 Skill 调用，不代表模型内部思考过程，也不代替最终结果校验。
"""


def _platform_context(execution, helper_command):
    interactive = execution.get("interactive", False)
    scope = (
        "\n\n### 平台执行约束（每轮适用）\n"
        "归档文件是已保存的上游结果，仅在现有沙箱权限允许时读取，不修改归档文件。"
        "只完成当前 Task 的目标并返回非空最终结果。工作流调度由平台负责；"
        + ("遵循 Skill 自身的人工确认要求，需要回复时暂停本轮并返回结构化等待状态。"
           if interactive else "人工确认由平台负责；不要自行等待人工输入。")
        + "不要执行后续 Task。可以按 Skill 需要使用可用工具。"
    )
    return (scope + _directory_context(execution) + _io_contract_context(execution)
            + _progress_tools(helper_command)
            + _skill_registry_context(execution, helper_command)
            + _result_contract(execution))


def _build_prompt(execution, helper_command, *, resume=False):
    """Every prompt gets identical platform rules, regardless of turn type."""
    business = _resume_context(execution) if resume else _initial_context(execution)
    return business + _platform_context(execution, helper_command)
