import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone


BEIJING_TIME = timezone(timedelta(hours=8))


def _timestamp(value):
    if not value:
        return None
    try:
        time = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return time.replace(tzinfo=time.tzinfo or timezone.utc).timestamp()


def beijing_time(value):
    timestamp = _timestamp(value)
    if timestamp is None:
        return value or "—"
    time = datetime.fromtimestamp(timestamp, BEIJING_TIME)
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _duration_text(seconds):
    seconds = max(0, seconds)
    if 0 < seconds < 1:
        return "< 1s"
    hours, remainder = divmod(int(seconds), 3600)
    minutes, seconds = divmod(remainder, 60)
    parts = [f"{value}{unit}" for value, unit in ((hours, "h"), (minutes, "m"), (seconds, "s")) if value]
    return " ".join(parts) or "0s"


def completed_duration(execution):
    if execution["status"] not in {"succeeded", "failed", "cancelled"}:
        return ""
    start = _timestamp(execution["started_at"])
    end = _timestamp(execution["ended_at"])
    if start is None or end is None or end < start:
        return ""
    return _duration_text(end - start)


def _task_io(raw, *, is_output=False):
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return {"text": raw}
    if value == {}:
        return None
    if isinstance(value, str):
        return {"text": value}
    if not isinstance(value, dict):
        return {"text": json.dumps(value, ensure_ascii=False, indent=2)}
    if is_output:
        text = next(
            (value[key] for key in ("text", "markdown")
             if isinstance(value.get(key), str) and value[key].strip()),
            "",
        )
        named_outputs = value.get("named_outputs") or {}
        if not named_outputs:
            return {"text": text} if text else None
        fields = []
        if text:
            fields.append({"label": "最终结果", "text": text, "nested": True})
        lines = [
            f"{name} → Artifact #{item.get('artifact_id')} · {item.get('path', '')} · SHA-256 {item.get('digest', '')}"
            for name, item in named_outputs.items() if isinstance(item, dict)
        ]
        if lines:
            fields.append({"label": "具名输出", "text": "\n".join(lines), "nested": True})
        return {"fields": fields} if fields else ({"text": text} if text else None)

    labels = {
        "skill": "Skill", "skills": "可用 Skill", "sha256": "SKILL.md SHA-256",
        "description": "Skill 简介", "output_files": "输出文件", "prompt": "Prompt", "depends_on": "前置依赖",
        "timeout_seconds": "超时", "message": "确认消息", "response": "确认意见",
        "skill_inputs": "Skill 输入声明", "skill_outputs": "Skill 输出声明",
        "inputs": "Agent 输入声明", "outputs": "Agent 输出声明",
        "input_bindings": "输入绑定",
    }
    if not is_output and value.get("type") == "agent":
        visible = {
            "skills": value.get("skills"),
            "prompt": value.get("prompt") or "未填写",
            "inputs": value.get("inputs"),
            "outputs": value.get("outputs"),
            "input_bindings": value.get("input_bindings"),
            "输出文件": "\n".join(value.get("output_files", [])),
            "depends_on": value.get("depends_on") or "无",
            "timeout_seconds": value.get("timeout_seconds") or "不限时",
        }
    elif not is_output and value.get("type") == "skill":
        visible = {
            "skill": value.get("skill"),
            "prompt": value.get("prompt") or "未填写",
            "输出文件": "\n".join(value.get("output_files", [])),
            "skill_inputs": value.get("skill_inputs"),
            "skill_outputs": value.get("skill_outputs"),
            "input_bindings": value.get("input_bindings"),
            "depends_on": value.get("depends_on") or "无",
            "timeout_seconds": value.get("timeout_seconds") or "不限时",
        }
    elif not is_output and value.get("type") == "approval":
        visible = {key: value.get(key) for key in ("message", "depends_on")}
    else:
        visible = value
    fields = []
    for key, item in visible.items():
        if item is None or item in ("", [], {}):
            continue
        nested = isinstance(item, (dict, list)) and key != "depends_on"
        if key == "depends_on" and isinstance(item, list):
            text = "、".join(map(str, item))
        elif key == "timeout_seconds" and isinstance(item, (int, float)):
            text = f"{item} 秒"
        elif isinstance(item, str):
            text = item
        else:
            text = json.dumps(item, ensure_ascii=False, indent=2)
        fields.append({"label": labels.get(key, key), "text": text, "nested": nested})
    return {"fields": fields} if fields else None


def flow_view(execution, task_runs, confirmations=None):
    """Build the execution tree and its timeline from persisted Task Runs."""
    tasks = [dict(row) for row in task_runs]
    roots = {task["id"]: task for task in tasks if task["task_type"] == "workflow"}
    children = defaultdict(list)
    workflow_tasks = {}
    for task in tasks:
        if task["id"] not in roots:
            children[task["parent_id"]].append(task)
        if task["task_type"] == "workflow_task":
            key = (task["parent_id"], task["external_id"].removeprefix("workflow:"))
            workflow_tasks[key] = task

    start = _timestamp(execution["started_at"])
    end = _timestamp(execution["ended_at"]) or datetime.now(timezone.utc).timestamp()
    rows = []

    def visit(siblings, depth=0):
        previous_phase = None
        for task in siblings:
            kind = task["task_type"]
            definition = json.loads(task["input_json"] or "{}") if kind in {"workflow_task", "skill_phase"} else {}
            prerequisites = []
            if kind == "workflow_task":
                for dependency_id in definition.get("depends_on", []):
                    dependency = workflow_tasks.get((task["parent_id"], dependency_id))
                    if dependency:
                        prerequisites.append(dependency)
            if kind == "skill_phase":
                if previous_phase:
                    prerequisites.append(previous_phase)
                previous_phase = task
            started_at, ended_at = task["started_at"], task["ended_at"]
            started = _timestamp(started_at)
            ended = _timestamp(ended_at)
            duration = (
                max(0, (ended if ended is not None else end) - started)
                if started is not None else None
            )
            duration_label = "—"
            if duration is not None:
                if ended is not None and duration == 0 and ("." not in started_at or "." not in ended_at):
                    duration_label = "< 1s"
                else:
                    duration_label = _duration_text(duration)
            active_label = None
            if definition.get("interactive"):
                interaction = json.loads(task["output_json"] or "{}").get("interaction", {})
                if isinstance(interaction.get("active_seconds"), (int, float)):
                    active_label = _duration_text(interaction["active_seconds"])
            input_view = _task_io(task["input_json"])
            resolved_inputs = task.get("resolved_inputs", [])
            if resolved_inputs:
                input_lines = [
                    f"{item.get('name')} ← Task {item.get('source_task_id') or item.get('from_task')} "
                    f"/ Task Run #{item.get('source_task_run_id')} / Artifact #{item.get('artifact_id')} "
                    f"({item.get('artifact_name')})"
                    + (f"（经审批节点 {item.get('from_task')}）"
                       if item.get("source_task_id") and item.get("from_task") != item.get("source_task_id") else "")
                    for item in resolved_inputs
                ]
                fields = input_view.get("fields", []) if input_view else []
                fields.append({
                    "label": "实际输入来源",
                    "text": "\n".join(input_lines),
                    "nested": True,
                })
                input_view = {"fields": fields}
            rows.append({
                **task,
                "depth": depth,
                "task_kind": definition.get("type", ""),
                "confirm_after": kind == "skill_phase" and bool(definition.get("confirm_after")),
                "confirmation": (confirmations or {}).get(task["external_id"]),
                "prerequisites": prerequisites,
                "start_time": started,
                "duration": duration,
                "duration_label": duration_label,
                "interactive": bool(definition.get("interactive")),
                "active_label": active_label,
                "input_view": input_view,
                "output_view": _task_io(task["output_json"], is_output=True),
            })
            visit(children[task["id"]], depth + 1)

    for root in roots.values():
        visit(children[root["id"]])
    visit(children[None])
    phase_chain = (
        len(rows) > 1 and rows[0]["task_type"] == "workflow_task"
        and all(row["task_type"] == "skill_phase" and row["parent_id"] == rows[0]["id"] for row in rows[1:])
    )
    span = max(0, end - start) if start is not None else 0
    scale = max(.001, span)
    for row in rows:
        offset = (
            max(0, row["start_time"] - start)
            if row["start_time"] is not None and start is not None else 0
        )
        row["offset"] = min(100, 100 * offset / scale)
        row["offset_label"] = _duration_text(offset)
        row["width"] = min(100, 100 * (row["duration"] or 0) / scale)
    return {
        "rows": rows,
        "phase_chain": phase_chain,
        "has_timed_phases": any(row["task_type"] == "skill_phase" and row["duration"] is not None for row in rows),
        "ticks": [(round(100 * index / 4), _duration_text(span * index / 4))
                  for index in range(5)] if span > 0 else [(0, "0s")],
        "current_attempt": max((task["attempt"] for task in roots.values()), default=1),
    }


def phase_reporting_incomplete(execution, task_runs):
    if execution["status"] != "succeeded":
        return False
    return any(phase["status"] == "not_reported" for phase in _current_attempt(task_runs)[1])


def _current_attempt(task_runs):
    latest_attempt = max(
        (task["attempt"] for task in task_runs if task["task_type"] == "workflow"),
        default=1,
    )
    tasks = [
        task for task in task_runs
        if task["task_type"] == "workflow_task" and task["attempt"] == latest_attempt
    ]
    parents = {task["id"] for task in tasks}
    phases = [
        task for task in task_runs
        if task["task_type"] == "skill_phase" and task["parent_id"] in parents
    ]
    calls = [
        task for task in task_runs
        if task["task_type"] == "skill_call" and task["parent_id"] in parents
    ]
    return tasks, phases, calls


def execution_overview(execution, task_runs):
    tasks, phases, calls = _current_attempt(task_runs)
    single_agent_task = (
        len(tasks) == 1
        and json.loads(tasks[0]["input_json"] or "{}").get("type") == "agent"
    )
    steps = phases or (calls if single_agent_task else []) or tasks
    start = _timestamp(execution["started_at"]) if execution["status"] != "queued" else None
    end = _timestamp(execution["ended_at"])
    if start is not None and end is None:
        end = datetime.now(timezone.utc).timestamp()
    elapsed = max(0, end - start) if start is not None else None
    return {
        "elapsed_seconds": round(elapsed) if elapsed is not None else None,
        "elapsed_label": _duration_text(elapsed) if elapsed is not None else "尚未开始",
        "kind": "阶段" if phases else "Skill 调用" if single_agent_task and calls else "任务",
        "total": len(steps),
        "completed": sum(step["status"] == "succeeded" for step in steps),
        "unreported": sum(step["status"] == "not_reported" for step in steps),
    }
