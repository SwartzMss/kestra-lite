function createStageLogs(container) {
  const groups = new Map();
  const active = new Map();
  function element(parent, tag, text) {
    const node = document.createElement(tag);
    node.textContent = text;
    parent.appendChild(node);
    return node;
  }

  function groupFor(phase) {
    const key = phase.id;
    if (!groups.has(key)) {
      const section = element(container, "section", "");
      section.className = "stage-log";
      const title = phase.name + (phase.attempt > 1 ? " · 尝试 " + phase.attempt : "");
      element(section, "h3", title);
      const raw = element(section, "pre", "");
      raw.className = "event-stream";
      groups.set(key, raw);
    }
    return groups.get(key);
  }

  function formatAgentLine(line) {
    try {
      const p = JSON.parse(line);
      if (p.truncated) return `[${p.type}] ${p.text || ""}（日志截断）`;
      switch (p.type) {
        case "agent.message.delta": return p.text || "";
        case "agent.log": return p.text || "";
        case "agent.tool.started":
        case "agent.tool.updated": return `[工具] ${p.title || p.tool_call_id || ""} ${p.status || ""}`;
        case "agent.plan.updated": return "[计划] " + (p.entries || []).map(e => `${e.content} (${e.status})`).join("\n");
        case "agent.permission.denied": return "[权限] 已拒绝额外工具授权";
        case "agent.permission.granted": return "[权限] 已自动批准工具授权";
        case "agent.turn.completed": return `[轮次结束] ${p.stop_reason}`;
        default: return line;
      }
    } catch (_) { return line; }
  }

  let ungroupedLog;
  function update(runs, events) {
    const phases = runs.filter(run => run.task_type === "skill_phase");
    const byId = new Map(phases.map(run => [run.id, run]));
    const runsById = new Map(runs.map(run => [run.id, run]));
    for (const event of events) {
      const type = event.event_type;
      const p = event.payload || {};
      const owner = event.task_run_id;
      let phase = byId.get(owner);
      if (!phase && p.phase_id) {
        phase = phases.find(run => run.external_id === "phase:" + owner + ":" + p.phase_id);
      }
      if (phase && type === "phase_started") {
        if (!active.has(phase.parent_id)) active.set(phase.parent_id, new Set());
        active.get(phase.parent_id).add(phase.id);
      }
      if (!phase && ["agent.stream", "artifact.created", "log", "message"].includes(type)) {
        const candidates = active.get(owner);
        if (candidates?.size === 1) phase = byId.get([...candidates][0]);
      }
      let line;
      if (type === "agent.stream") line = formatAgentLine(p.line);
      else if (type === "skill_started") line = "[Skill 开始] " + (p.name || "") + " · 调用 " + (p.step_id || "");
      else if (type === "skill_completed") line = "[Skill 完成] 调用 " + (p.step_id || "") + " · " + (p.output?.text || "已完成");
      else if (type === "skill_failed") line = "[Skill 失败] 调用 " + (p.step_id || "") + " · " + (p.error || "执行失败");
      else line = "[" + type + "] " + JSON.stringify(p);
      if (type.startsWith("task.") && type !== "task.started") active.delete(owner);
      if (!phase) {
        let task = runsById.get(owner);
        while (task && task.task_type !== "workflow_task") task = runsById.get(task.parent_id);
        if (task) {
          groupFor(task).append(document.createTextNode(line + "\n"));
          continue;
        }
        if (!ungroupedLog) {
          ungroupedLog = element(container, "pre", "");
          ungroupedLog.className = "event-stream";
        }
        ungroupedLog.append(document.createTextNode(line + "\n"));
        continue;
      }
      groupFor(phase).append(document.createTextNode(line + "\n"));
      if (type === "phase_completed") active.get(phase.parent_id)?.delete(phase.id);
    }
  }

  return {update};
}
