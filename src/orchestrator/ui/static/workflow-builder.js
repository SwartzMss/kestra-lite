/* One definition model; form, topology and JSON are derived views. */
(function () {
  "use strict";
  const MAX_TASKS = 20;
  const MAX_JSON = 30000;
  function newTask(tasks, type, id) {
    const prior = tasks.at(-1);
    const upstream = type === "approval" ? [...tasks].reverse().find(t => t.type !== "approval") : prior;
    const common = {id, type, name: type === "approval" ? "人工确认" : "", depends_on: upstream ? [upstream.id] : []};
    if (type === "approval") return {...common, message: "请确认上游任务结果，是否继续？"};
    if (type === "agent") return {...common, skills: [], inputs: [], outputs: [], input_bindings: [], prompt: "", output_files: [], timeout_seconds: null, interactive: true};
    return {...common, skill: "", prompt: "", timeout_seconds: null, interactive: true};
  }
  function moveTask(tasks, index, offset) {
    const next = index + offset;
    if (next < 0 || next >= tasks.length) return false;
    [tasks[index], tasks[next]] = [tasks[next], tasks[index]];
    return true;
  }
  function dependents(tasks, id) {
    return tasks.filter(t => t.depends_on.includes(id));
  }
  function ancestors(tasks, taskId) {
    const byId = new Map(tasks.map(task => [task.id, task]));
    const result = new Set(), pending = [...(byId.get(taskId)?.depends_on || [])];
    while (pending.length) {
      const id = pending.pop();
      if (result.has(id) || !byId.has(id)) continue;
      result.add(id);
      pending.push(...byId.get(id).depends_on);
    }
    return result;
  }
  function inputCandidates(tasks, task, inputName, definitions = new Map()) {
    const upstream = ancestors(tasks, task.id);
    const candidates = [];
    // Keep candidate order aligned with the Workflow definition, not DFS Set order.
    for (const producer of tasks) {
      const producerId = producer.id;
      if (!upstream.has(producerId) || producer.type === "approval") continue;
      const contract = producer.type === "skill" ? (definitions.get(producer.skill) || {}) : {};
      const outputs = producer.type === "agent" ? (producer.outputs || []) : (contract.outputs || producer.skill_outputs || []);
      if (!outputs.length) continue;
      const approvals = tasks.filter(gate =>
        upstream.has(gate.id) && gate.type === "approval"
        && gate.depends_on.length === 1 && gate.depends_on[0] === producerId
      ).map(gate => gate.id);
      // Approval Tasks only depend on one Skill, so direct gates are sibling candidates.
      for (const sourceId of approvals.length ? approvals : [producerId]) {
        for (const output of outputs) {
          if (!candidates.some(item => item.from_task === sourceId && item.output === output.name)) {
            candidates.push({input: inputName, from_task: sourceId, output: output.name});
          }
        }
      }
    }
    return candidates;
  }
  function declaredOutputPaths(contract = {}, task = {}) {
    const outputs = task.type === "agent" ? (task.outputs || []) : (contract.outputs || task.skill_outputs || []);
    return [...new Set(outputs.map(item => typeof item.path === "string" ? item.path.trim() : "")
      .filter(Boolean))];
  }
  function displayedOutputFiles(task, contract = {}) {
    return [...new Set([...declaredOutputPaths(contract, task), ...(task.output_files || [])])];
  }
  function extraOutputFiles(value, contract = {}, task = {}) {
    const declared = new Set(declaredOutputPaths(contract, task));
    return [...new Set(value.split("\n").map(line => line.trim()).filter(line => line && !declared.has(line)))];
  }
  function reconcileBindings(tasks, definitions = new Map()) {
    for (const task of tasks) {
      if (task.type === "approval") continue;
      const contract = task.type === "skill" ? (definitions.get(task.skill) || {}) : {};
      const inputs = task.type === "agent" ? (task.inputs || []) : (contract.inputs || task.skill_inputs || []);
      const existing = new Map();
      for (const binding of task.input_bindings || []) {
        if (!existing.has(binding.input)) existing.set(binding.input, []);
        existing.get(binding.input).push(binding);
      }
      const next = [];
      for (const input of inputs) {
        const candidates = inputCandidates(tasks, task, input.name, definitions);
        const current = existing.get(input.name) || [];
        const retained = current.filter(binding => candidates.some(candidate =>
          candidate.from_task === binding.from_task && candidate.output === binding.output));
        if (retained.length) {
          next.push(...retained);
        } else {
          const exactMatches = candidates.filter(candidate => candidate.output === input.name);
          if (exactMatches.length === 1) next.push(exactMatches[0]);
        }
      }
      task.input_bindings = next;
    }
    return tasks;
  }

  function validateAgentIo(tasks, task, definitions, label) {
    const inputs = task.inputs || [];
    const outputs = task.outputs || [];
    const validName = value => typeof value === "string"
      && /^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$/.test(value)
      && !value.endsWith(".");
    const inputNames = new Set();
    for (const item of inputs) {
      if (!item || !validName(item.name))
        return label + "：Agent 输入名称格式无效。";
      const key = item.name.toLocaleLowerCase();
      if (inputNames.has(key)) return label + "：Agent 输入存在重复名称。";
      inputNames.add(key);
      if (typeof item.required !== "boolean")
        return label + "：输入 " + item.name + " 的 required 必须是布尔值。";
    }
    const outputNames = new Set();
    const outputPaths = [];
    for (const item of outputs) {
      if (!item || !validName(item.name))
        return label + "：Agent 输出名称格式无效。";
      if (outputNames.has(item.name)) return label + "：Agent 输出存在重复名称。";
      outputNames.add(item.name);
      if (typeof item.path !== "string" || !item.path.trim())
        return label + "：输出 " + item.name + " 必须声明文件路径。";
      const path = item.path.trim().replace(/\\/g, "/");
      const parts = path.split("/");
      if (path.length > 512 || path.startsWith("/") || /^[A-Za-z]:/.test(path)
          || path.includes(":") || path.includes("*") || path.includes("?")
          || path.includes("[") || path.includes("]")
          || parts.some(part => !part || part === "." || part === "..")
          || parts[0].toLocaleLowerCase() === ".kestra")
        return label + "：输出 " + item.name + " 必须使用安全的 Workspace 相对文件路径。";
      const key = parts.join("/").toLocaleLowerCase();
      if (outputPaths.some(existing => key === existing || key.startsWith(existing + "/")
          || existing.startsWith(key + "/")))
        return label + "：Agent outputs 路径冲突或存在父子路径重叠。";
      outputPaths.push(key);
    }
    const bindings = new Map();
    for (const binding of task.input_bindings || []) {
      if (!inputNames.has(String(binding.input || "").toLocaleLowerCase()))
        return label + "：绑定了未声明的输入 " + (binding.input || "") + "。";
      if (!bindings.has(binding.input)) bindings.set(binding.input, []);
      bindings.get(binding.input).push(binding);
    }
    for (const input of inputs) {
      const candidates = inputCandidates(tasks, task, input.name, definitions);
      const selected = bindings.get(input.name) || [];
      if (selected.some(binding => !candidates.some(candidate =>
        candidate.from_task === binding.from_task && candidate.output === binding.output)))
        return label + "：输入 " + input.name + " 的来源已失效，请重新选择。";
      if (input.required && !selected.length && candidates.length === 0)
        return label + "：必需输入 " + input.name + " 没有匹配的前置输出。";
      if (input.required && !selected.length && candidates.length
          && !(candidates.length === 1 && candidates[0].output === input.name))
        return label + "：必需输入 " + input.name + " 至少选择一个来源。";
    }
    return "";
  }
  function topology(tasks) {
    const byId = new Map(tasks.map(t => [t.id, t]));
    if (byId.size !== tasks.length) return {error: "Task ID 重复"};
    for (const task of tasks) {
      if (task.depends_on.some(id => !byId.has(id))) return {error: "存在未定义的依赖"};
    }
    const done = new Set(), layers = [];
    while (done.size < tasks.length) {
      const layer = tasks.filter(t => !done.has(t.id) && t.depends_on.every(id => done.has(id)));
      if (!layer.length) return {error: "依赖存在循环，无法生成 DAG"};
      layers.push(layer);
      layer.forEach(t => done.add(t.id));
    }
    return {layers};
  }
  function validate(tasks, name, skills, scanned, definitions = new Map()) {
    if (!name.trim() || name.trim().length > 120) return "请输入有效的 Workflow 名称。";
    if (!tasks.length) return "请至少添加一个任务。";
    if (tasks.length > MAX_TASKS) return "一个 Workflow 最多可添加 20 个任务。";
    const graph = topology(tasks);
    if (graph.error) return graph.error;
    if (!scanned) return "Skill 列表尚未加载。";
    for (const task of tasks) {
      const label = task.name.trim() || task.id;
      if (task.name.trim().length > 120) return label + "：名称过长。";
      if (task.type === "approval") {
        if (task.depends_on.length !== 1 || !tasks.some(t => t.id === task.depends_on[0] && ["skill", "agent"].includes(t.type)))
          return label + "：请选择一个前置 Skill Task 或 Agent Task。";
        if (task.message.length > 1000) return label + "：确认消息过长。";
      } else if (task.type === "agent") {
        if (!Array.isArray(task.skills) || task.skills.length < 1 || task.skills.length > 10)
          return label + "：请选择 1 到 10 个可用 Skill。";
        if (new Set(task.skills).size !== task.skills.length)
          return label + "：不能重复选择同一个 Skill。";
        if (!task.prompt.trim()) return label + "：请填写 Agent Task 的任务目标。";
        for (const skill of task.skills) {
          if (!skills.includes(skill)) return label + "：存在不可用的 Skill：" + skill;
          if (definitions.get(skill)?.error) return label + "：Skill " + skill + " 的 SKILL.md 无法解析。";
        }
        const ioError = validateAgentIo(tasks, task, definitions, label);
        if (ioError) return ioError;
        if (task.prompt.trim().length > 20000) return label + "：Prompt 不能超过 20000 个字符。";
        if (task.timeout_seconds !== null && (!Number.isInteger(task.timeout_seconds) || task.timeout_seconds < 1 || task.timeout_seconds > 86400))
          return label + "：超时须为 1–86400 秒的整数。";
      } else {
        if (!skills.includes(task.skill)) return label + "：请选择列表中可用的 Skill。";
        const contract = definitions.get(task.skill) || {};
        if (contract.error) return label + "：Skill I/O 声明无效，请先修复 SKILL.md。";
        const inputs = contract.inputs || task.skill_inputs || [];
        const bindings = new Map();
        for (const binding of task.input_bindings || []) {
          if (!bindings.has(binding.input)) bindings.set(binding.input, []);
          bindings.get(binding.input).push(binding);
        }
        for (const input of inputs) {
          const candidates = inputCandidates(tasks, task, input.name, definitions);
          const selected = bindings.get(input.name) || [];
          if (selected.some(binding => !candidates.some(candidate =>
            candidate.from_task === binding.from_task && candidate.output === binding.output)))
            return label + "：输入 " + input.name + " 的来源已失效，请重新选择。";
          if (input.required && !selected.length && candidates.length === 0)
            return label + "：必需输入 " + input.name + " 没有匹配的前置输出。";
          if (input.required && !selected.length && candidates.length
              && !(candidates.length === 1 && candidates[0].output === input.name))
            return label + "：必需输入 " + input.name + " 至少选择一个来源。";
        }
        if (task.prompt.trim().length > 20000) return label + "：Prompt 不能超过 20000 个字符。";
        if (task.timeout_seconds !== null && (!Number.isInteger(task.timeout_seconds) || task.timeout_seconds < 1 || task.timeout_seconds > 86400))
          return label + "：超时须为 1–86400 秒的整数。";
      }
    }
    if (serialize(tasks).length > MAX_JSON) return "Task Definition 超过 30000 字符，请缩短输入。";
    return "";
  }
  function taskName(task) {
    return task.name.trim() || (task.type === "agent" ? "Agent Task" : task.skill || task.id);
  }
  function dependencyLabel(task) {
    return taskName(task) + " (" + task.id + ")";
  }
  function serialize(tasks, pretty = false) {
    return JSON.stringify(tasks.map(task => {
      const common = {id: task.id, type: task.type, name: taskName(task), depends_on: [...task.depends_on]};
      if (task.type === "approval") return {...common, message: task.message};
      if (task.type === "agent") return {...common, skills: [...task.skills], agent: "trae",
        prompt: task.prompt.trim(), timeout_seconds: task.timeout_seconds,
        ...(task.inputs?.length ? {inputs: task.inputs} : {}),
        ...(task.outputs?.length ? {outputs: task.outputs} : {}),
        ...(task.input_bindings?.length ? {input_bindings: task.input_bindings} : {}),
        ...(task.output_files?.length ? {output_files: task.output_files} : {}),
        interactive: true};
      return {...common, skill: task.skill, agent: "trae", prompt: task.prompt.trim(), timeout_seconds: task.timeout_seconds,
        ...(task.output_files?.length ? {output_files: task.output_files} : {}),
        ...(task.input_bindings?.length ? {input_bindings: task.input_bindings} : {}),
        interactive: true};
    }), null, pretty ? 2 : 0);
  }

  function graphLayout(tasks) {
    const model = topology(tasks);
    if (model.error || !tasks.length) return model;
    const W = 240, BASE_H = 76, DX = 26, DY = 58, PAD = 18;
    const wrapName = value => {
      const chars = Array.from(value || "");
      const lines = [];
      while (chars.length) lines.push(chars.splice(0, 25).join(""));
      return lines.length ? lines : [""];
    };
    const nameLines = new Map(tasks.map(task => [task.id, wrapName(taskName(task))]));
    const nodeHeights = new Map(tasks.map(task => [
      task.id, BASE_H + Math.max(0, nameLines.get(task.id).length - 1) * 18,
    ]));
    const rowHeights = model.layers.map(layer =>
      Math.max(...layer.map(task => nodeHeights.get(task.id))));
    const rowTops = [];
    let cursorY = PAD;
    rowHeights.forEach((height, index) => {
      rowTops[index] = cursorY;
      cursorY += height + (index < rowHeights.length - 1 ? DY : 0);
    });
    const layerById = new Map();
    model.layers.forEach((layer, row) => layer.forEach(task => layerById.set(task.id, row)));
    const edges = tasks.flatMap(task => task.depends_on.map(id => ({
      from: id, to: task.id, long: layerById.get(task.id) - layerById.get(id) > 1,
    })));
    const sideWidth = edges.filter(edge => edge.long).length * 8;
    const innerWidth = Math.max(280, ...model.layers.map(layer => layer.length * (W+DX) - DX + PAD*2));
    const width = innerWidth + sideWidth;
    const height = cursorY + PAD;
    const positions = new Map();
    model.layers.forEach((layer, row) => layer.forEach((task, col) =>
      positions.set(task.id, {
        x:sideWidth+(innerWidth-(layer.length*(W+DX)-DX))/2+col*(W+DX),
        y:rowTops[row] + (rowHeights[row]-nodeHeights.get(task.id))/2,
        h:nodeHeights.get(task.id),
      })));
    const outgoing = new Map(), incoming = new Map();
    for (const edge of edges) {
      if (!outgoing.has(edge.from)) outgoing.set(edge.from, []);
      if (!incoming.has(edge.to)) incoming.set(edge.to, []);
      outgoing.get(edge.from).push(edge);
      incoming.get(edge.to).push(edge);
    }
    for (const group of outgoing.values()) group.sort((a,b) => positions.get(a.to).x-positions.get(b.to).x);
    for (const group of incoming.values()) group.sort((a,b) => positions.get(a.from).x-positions.get(b.from).x);
    let lane = 0;
    const port = (group, edge) => 12 + (W-24)*(group.indexOf(edge)+1)/(group.length+1);
    for (const edge of edges) {
      const from=positions.get(edge.from), to=positions.get(edge.to);
      const out=outgoing.get(edge.from), inc=incoming.get(edge.to);
      const x1=from.x+port(out,edge), x2=to.x+port(inc,edge);
      const y1=from.y+from.h, y2=to.y;
      if (edge.long) {
        const x=8+8*(lane++);
        const exitY=y1+8+20*(out.indexOf(edge)+1)/(out.length+1);
        const entryY=y2-8-20*(inc.indexOf(edge)+1)/(inc.length+1);
        edge.path="M"+x1+" "+y1+" V"+exitY+" H"+x+" V"+entryY+" H"+x2+" V"+y2;
      } else {
        const mid=(y1+y2)/2;
        edge.path="M"+x1+" "+y1+" C"+x1+" "+mid+" "+x2+" "+mid+" "+x2+" "+y2;
      }
    }
    return {layers:model.layers, width, height, positions, edges, nodeWidth:W, nodeHeight:BASE_H, nodeHeights, nameLines};
  }
  if (typeof module !== "undefined" && module.exports) {
    module.exports = {newTask, moveTask, dependents, ancestors, inputCandidates, reconcileBindings, topology, validate, serialize, graphLayout, dependencyLabel, declaredOutputPaths, displayedOutputFiles, extraOutputFiles};
  }
  if (typeof document === "undefined") return;
  const get = id => document.getElementById(id);
  const form = get("workflow-form");
  if (!form) return;
  const cards = get("builder-cards"), graph = get("builder-graph"), name = get("workflow-name");
  const scanStatus = get("builder-scan-status");
  const save = get("builder-save"), errorNode = get("builder-error"), controls = get("builder-controls");
  const tasks = JSON.parse(get("workflow-tasks").value);
  let serial = 0, skills = [], skillDefinitions = new Map(), scanned = false, saving = false, validationRequested = false;
  const element = (tag, text, cls) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  };
  function button(text, title, callback, disabled = false) {
    const node = element("button", text);
    node.type = "button";
    node.title = title;
    node.setAttribute("aria-label", title);
    node.disabled = disabled;
    node.addEventListener("click", callback);
    return node;
  }
  function field(parent, label, control, id) {
    const wrapper = element("div", undefined, "field");
    control.id = id;
    const caption = element("label", label);
    caption.htmlFor = id;
    wrapper.append(caption, control);
    parent.append(wrapper);
  }
  function edit(task, prop, value) {
    task[prop] = value;
    errorNode.hidden = true;
    reconcileBindings(tasks, skillDefinitions);
    updateViews();
    // Keep input focus/caret; update labels without rebuilding the form.
    const title = get("title-" + task.id);
    if (title) title.textContent = (tasks.indexOf(task)+1) + ". " + (taskName(task));
    for (const node of cards.querySelectorAll("[data-dependency-label]")) {
      if (node.dataset.dependencyLabel === task.id) node.textContent = dependencyLabel(task);
    }
    for (const option of cards.querySelectorAll("option[data-dependency-option]")) {
      if (option.dataset.dependencyOption === task.id) option.textContent = dependencyLabel(task);
    }
  }
  function input(task, prop, type, max) {
    const node = document.createElement(type === "textarea" ? "textarea" : "input");
    if (type !== "textarea") node.type = type;
    else node.rows = 3;
    if (max) node.maxLength = max;
    node.value = task[prop] ?? "";
    node.addEventListener("input", () => edit(task, prop, type === "number" ? (node.value === "" ? (node.validity.badInput ? NaN : null) : node.valueAsNumber) : node.value));
    return node;
  }

  function renderAgentIo(card, task) {
    task.inputs = Array.isArray(task.inputs) ? task.inputs : [];
    task.outputs = Array.isArray(task.outputs) ? task.outputs : [];
    task.input_bindings = Array.isArray(task.input_bindings) ? task.input_bindings : [];
    const section = element("fieldset", undefined, "field agent-io-contract");
    section.append(element("legend", "Workflow I/O 契约"));
    section.append(element("small",
      "定义 Agent Task 对外提供的输入和输出；Agent 内部调用的 Skill 不需要逐个声明。",
      "muted"));
    const inputsGroup = element("div", undefined, "agent-io-group");
    inputsGroup.append(element("strong", "输入定义"));
    if (!task.inputs.length) inputsGroup.append(element("small", "暂无输入；可以直接执行或只使用上游上下文。", "muted"));
    task.inputs.forEach((definition, index) => {
      const row = element("div", undefined, "agent-io-row");
      const name = element("input");
      name.type = "text";
      name.maxLength = 80;
      name.placeholder = "例如 source";
      name.value = definition.name || "";
      name.addEventListener("input", () => {
        definition.name = name.value;
        reconcileBindings(tasks, skillDefinitions);
        updateViews();
      });
      name.addEventListener("change", refresh);
      field(row, "输入名称", name, task.id + "-agent-input-" + index + "-name");
      const required = element("input");
      required.type = "checkbox";
      required.checked = definition.required !== false;
      required.addEventListener("change", () => {
        definition.required = required.checked;
        updateViews();
        refresh();
      });
      field(row, "必需", required, task.id + "-agent-input-" + index + "-required");
      row.append(button("删除", "删除输入 " + (definition.name || index + 1), () => {
        task.inputs.splice(index, 1);
        reconcileBindings(tasks, skillDefinitions);
        refresh();
      }));
      inputsGroup.append(row);
    });
    inputsGroup.append(button("添加输入", "添加一个具名输入", () => {
      let index = 1;
      while (task.inputs.some(item => item.name === "input_" + index)) index++;
      task.inputs.push({name: "input_" + index, required: true});
      refresh();
    }));
    section.append(inputsGroup);

    const outputsGroup = element("div", undefined, "agent-io-group");
    outputsGroup.append(element("strong", "输出定义"));
    if (!task.outputs.length) outputsGroup.append(element("small", "暂无具名输出；可继续使用额外输出文件规则。", "muted"));
    task.outputs.forEach((definition, index) => {
      const row = element("div", undefined, "agent-io-row");
      const name = element("input");
      name.type = "text";
      name.maxLength = 80;
      name.placeholder = "例如 analysis";
      name.value = definition.name || "";
      name.addEventListener("input", () => {
        definition.name = name.value;
        reconcileBindings(tasks, skillDefinitions);
        updateViews();
      });
      name.addEventListener("change", refresh);
      field(row, "输出名称", name, task.id + "-agent-output-" + index + "-name");
      const path = element("input");
      path.type = "text";
      path.maxLength = 512;
      path.placeholder = "例如 reports/analysis.md";
      path.value = definition.path || "";
      path.addEventListener("input", () => {
        definition.path = path.value;
        updateViews();
      });
      path.addEventListener("change", refresh);
      field(row, "文件路径", path, task.id + "-agent-output-" + index + "-path");
      row.append(button("删除", "删除输出 " + (definition.name || index + 1), () => {
        task.outputs.splice(index, 1);
        reconcileBindings(tasks, skillDefinitions);
        refresh();
      }));
      outputsGroup.append(row);
    });
    outputsGroup.append(button("添加输出", "添加一个具名文件输出", () => {
      let index = 1;
      while (task.outputs.some(item => item.name === "result_" + index)) index++;
      task.outputs.push({name: "result_" + index, path: "reports/result_" + index + ".md"});
      refresh();
    }));
    section.append(outputsGroup);

    const bindingsGroup = element("div", undefined, "agent-io-group");
    bindingsGroup.append(element("strong", "输入来源"));
    if (!task.inputs.length) {
      bindingsGroup.append(element("small", "添加输入定义后，可以选择上游 Task 的具名输出。", "muted"));
    }
    for (const inputDefinition of task.inputs) {
      const candidates = inputCandidates(tasks, task, inputDefinition.name, skillDefinitions);
      const selected = task.input_bindings.filter(item => item.input === inputDefinition.name);
      const choices = element("div", undefined, "builder-input-choices");
      if (candidates.length) {
        for (const candidate of candidates) {
          const sourceTask = tasks.find(item => item.id === candidate.from_task);
          const sourceLabel = sourceTask ? dependencyLabel(sourceTask) : candidate.from_task;
          const wrapper = element("label", undefined, "builder-input-choice");
          const checkbox = element("input");
          checkbox.type = "checkbox";
          checkbox.checked = selected.some(item =>
            item.from_task === candidate.from_task && item.output === candidate.output);
          checkbox.addEventListener("change", () => {
            task.input_bindings = task.input_bindings.filter(item =>
              item.input !== inputDefinition.name
              || item.from_task !== candidate.from_task || item.output !== candidate.output);
            if (checkbox.checked) task.input_bindings.push(candidate);
            reconcileBindings(tasks, skillDefinitions);
            refresh();
          });
          wrapper.append(checkbox, element("span", sourceLabel + " · " + candidate.output));
          choices.append(wrapper);
        }
        field(bindingsGroup,
          inputDefinition.name + (inputDefinition.required ? "（必需，可多选）" : "（可选，可多选）"),
          choices, task.id + "-agent-binding-" + inputDefinition.name);
        bindingsGroup.append(element("small",
          selected.length ? "已选择 " + selected.length + " 个上游文件" :
            inputDefinition.required ? "至少选择一个上游文件" : "未选择（可选输入）",
          selected.length || !inputDefinition.required ? "muted" : "error-text"));
      } else {
        bindingsGroup.append(element("small",
          inputDefinition.name + "：" + (inputDefinition.required ? "缺少必需输入的上游输出" : "未绑定（可选输入）"),
          inputDefinition.required ? "error-text" : "muted"));
      }
    }
    section.append(bindingsGroup);
    card.append(section);
  }
  function renderCards() {
    cards.replaceChildren();
    tasks.forEach((task, index) => {
      const card = element("article", undefined, "builder-card");
      card.dataset.type = task.type;
      const header = element("div", undefined, "builder-card-header");
      const title = element("strong", (index+1) + ". " + (taskName(task)));
      title.id = "title-" + task.id;
      header.append(title, element("span", task.type === "approval" ? "Approval" : task.type === "agent" ? "Agent" : "Skill", "tag"));
      header.append(button("↑", "上移 " + task.id, () => {moveTask(tasks, index, -1); refresh();}, index === 0),
        button("↓", "下移 " + task.id, () => {moveTask(tasks, index, 1); refresh();}, index === tasks.length - 1),
        button("删除", "删除 " + task.id, () => {
          if (dependents(tasks, task.id).length) return;
          tasks.splice(index, 1); refresh();
        }, dependents(tasks, task.id).length > 0));
      card.append(header, element("small", task.id, "mono muted"));
      field(card, "展示名称（选填）", input(task, "name", "text", 120), task.id + "-name");
      if (task.type === "skill") {
        const select = element("select");
        select.append(new Option("选择 Skill", ""));
        skills.forEach(skill => {
          const definition = skillDefinitions.get(skill) || {};
          const description = typeof definition.description === "string" ? definition.description.trim() : "";
          const compact = description.replace(/\s+/g, " ");
          const chars = Array.from(compact);
          const summary = chars.length > 100 ? chars.slice(0, 99).join("") + "…" : compact;
          const option = new Option(summary ? skill + " — " + summary : skill + " — 暂无简介", skill);
          option.title = description || "暂无简介";
          select.append(option);
        });
        if (task.skill && !skills.includes(task.skill)) select.append(new Option(task.skill + "（不可用）", task.skill));
        select.value = task.skill;
        select.addEventListener("change", () => {
          task.skill = select.value;
          task.input_bindings = [];
          reconcileBindings(tasks, skillDefinitions);
          refresh();
        });
        field(card, "Skill", select, task.id + "-skill");
        const contract = skillDefinitions.get(task.skill) || {};
        if (task.skill) {
          const description = typeof contract.description === "string" ? contract.description.trim() : "";
          const descriptionBox = element("div", undefined, "builder-skill-description");
          descriptionBox.id = task.id + "-skill-description";
          descriptionBox.append(element("strong", "Skill 说明", "builder-skill-description-title"));
          const descriptionText = description
            || (contract.error
              ? "SKILL.md 元数据解析失败，无法读取简介。"
              : skills.includes(task.skill)
                ? "该 Skill 暂未提供简介。"
                : "该 Skill 当前不可用，无法读取简介。");
          descriptionBox.append(element("p", descriptionText, description ? "builder-skill-description-text" : "muted"));
          card.append(descriptionBox);
        }
        const inputs = contract.inputs || task.skill_inputs || [];
        if (contract.error) {
          card.append(element("small", "Skill I/O 声明无效：" + contract.error, "error-text"));
        } else if (inputs.length) {
          const summary = element("div", undefined, "builder-contract");
          summary.append(element("small", "输入：" + inputs.map(item => item.name + (item.required ? "（必需）" : "（可选）")).join("、"), "muted"));
          card.append(summary);
          for (const inputDefinition of inputs) {
            const candidates = inputCandidates(tasks, task, inputDefinition.name, skillDefinitions);
            const selected = (task.input_bindings || []).filter(item => item.input === inputDefinition.name);
            // Always render the multi-select, even for one unique name match.
            // reconcileBindings preselects that match, but users must still see and
            // control the actual input-file selection.
            if (candidates.length > 0) {
              const choices = element("div", undefined, "builder-input-choices");
              for (const candidate of candidates) {
                const sourceTask = tasks.find(item => item.id === candidate.from_task);
                const sourceLabel = sourceTask ? dependencyLabel(sourceTask) : candidate.from_task;
                const wrapper = element("label", undefined, "builder-input-choice");
                const checkbox = element("input");
                checkbox.type = "checkbox";
                checkbox.checked = selected.some(item =>
                  item.from_task === candidate.from_task && item.output === candidate.output);
                checkbox.addEventListener("change", () => {
                  task.input_bindings = (task.input_bindings || []).filter(item =>
                    item.input !== inputDefinition.name
                    || item.from_task !== candidate.from_task || item.output !== candidate.output);
                  if (checkbox.checked) task.input_bindings.push(candidate);
                  reconcileBindings(tasks, skillDefinitions);
                  refresh();
                });
                wrapper.append(checkbox, element("span", sourceLabel + " · " + candidate.output));
                choices.append(wrapper);
              }
              field(card, "输入 " + inputDefinition.name + (inputDefinition.required ? "（必需，可多选）" : "（可选，可多选）"),
                choices, task.id + "-input-" + inputDefinition.name);
              card.append(element("small",
                selected.length ? "已选择 " + selected.length + " 个上游文件" :
                  inputDefinition.required ? "至少选择一个上游文件" : "未选择（可选输入）",
                selected.length || !inputDefinition.required ? "muted" : "error-text"));
            } else {
              const message = candidates.length === 1
                ? "自动绑定：" + dependencyLabel(tasks.find(item => item.id === candidates[0].from_task)) + " · " + inputDefinition.name
                : inputDefinition.required ? "缺少必需输入的上游输出" : "未绑定（可选输入）";
              card.append(element("small", inputDefinition.name + "：" + message,
                candidates.length || !inputDefinition.required ? "muted" : "error-text"));
            }
          }
        }
        const prompt = input(task, "prompt", "textarea", 20000);
        prompt.placeholder = "留空时按 Skill 的说明执行";
        field(card, "Prompt（选填）", prompt, task.id + "-prompt");
        const outputFilesEditor = element("textarea");
        outputFilesEditor.rows = 2;
        outputFilesEditor.placeholder = "每行一个，例如 *.xlsx 或 reports/*.pdf";
        outputFilesEditor.value = displayedOutputFiles(task, contract).join("\n");
        outputFilesEditor.addEventListener("input", () => {
          edit(task, "output_files", extraOutputFiles(outputFilesEditor.value, contract, task));
          // Skill-declared paths are part of its I/O contract and remain present;
          // this field is also where users can append additional collection patterns.
          outputFilesEditor.value = displayedOutputFiles(task, contract).join("\n");
        });
        field(card, "输出文件（选填）", outputFilesEditor, task.id + "-outputs");
        if (declaredOutputPaths(contract, task).length) {
          card.append(element("small", "已自动填入 Skill 声明的输出文件；可在下方追加其他文件匹配规则。", "muted"));
        }
        const timeout = input(task, "timeout_seconds", "number");
        timeout.min = "1"; timeout.max = "86400"; timeout.step = "1"; timeout.placeholder = "不限制";
        field(card, "超时（秒，选填）", timeout, task.id + "-timeout");
      } else if (task.type === "agent") {
        task.skills = Array.isArray(task.skills) ? [...task.skills] : [];
        const picker = element("div", undefined, "agent-skill-picker");
        const search = element("input");
        search.type = "search";
        search.placeholder = "搜索 Skill 名称或简介";
        search.autocomplete = "off";
        search.id = task.id + "-skills-search";
        search.setAttribute("aria-label", "搜索可用 Skill");

        const searchLabel = element("label", undefined, "agent-skill-search");
        searchLabel.append(element("span", "搜索 Skill"), search);
        const toolbar = element("div", undefined, "agent-skill-picker-toolbar");
        const actions = element("div", undefined, "agent-skill-picker-actions");
        let visibleUnselected = [];
        const selectVisible = button("全选当前结果", "选择当前搜索结果中的全部 Skill（最多 10 个）", () => {
          if (task.skills.length + visibleUnselected.length > 10) return;
          task.skills = [...task.skills, ...visibleUnselected];
          updatePicker();
          updateViews();
        });
        const clear = button("清空已选", "取消所有已选择的 Skill", () => {
          task.skills = [];
          updatePicker();
          updateViews();
        });
        selectVisible.classList.add("agent-skill-select-all");
        clear.classList.add("agent-skill-clear");
        actions.append(selectVisible, clear);
        toolbar.append(searchLabel, actions);
        picker.append(toolbar);

        const meta = element("div", undefined, "agent-skill-picker-meta");
        const count = element("strong", "已选择 0 / 10", "agent-skill-count");
        count.setAttribute("aria-live", "polite");
        const resultCount = element("span", "当前显示 0 个");
        meta.append(count, resultCount);
        picker.append(meta);

        const selectedArea = element("div", undefined, "agent-skill-selected");
        selectedArea.append(element("span", "已选 Skill", "agent-skill-selected-label"));
        const selectedItems = element("div", undefined, "agent-skill-selected-items");
        selectedItems.setAttribute("role", "list");
        selectedArea.append(selectedItems);
        picker.append(selectedArea);

        const list = element("div", undefined, "agent-skill-list");
        list.setAttribute("role", "group");
        list.setAttribute("aria-label", "可用 Skill");
        const empty = element("p", "没有匹配的 Skill。", "agent-skill-empty muted");
        empty.hidden = true;
        const optionRows = [];
        skills.forEach(skill => {
          const definition = skillDefinitions.get(skill) || {};
          const description = typeof definition.description === "string" ? definition.description.trim() : "";
          const label = element("label", undefined, "agent-skill-option");
          const checkbox = element("input");
          checkbox.type = "checkbox";
          checkbox.value = skill;
          checkbox.checked = task.skills.includes(skill);
          checkbox.setAttribute("aria-label", skill);
          const copy = element("span", undefined, "agent-skill-option-copy");
          copy.append(
            element("strong", skill, "agent-skill-option-name"),
            element("small", description || "暂无简介", "agent-skill-option-description")
          );
          label.append(checkbox, copy);
          list.append(label);
          optionRows.push({skill, description, label, checkbox});
          checkbox.addEventListener("change", () => {
            if (checkbox.checked) {
              if (task.skills.length >= 10) {
                checkbox.checked = false;
                hint.textContent = "最多选择 10 个 Skill；请先移除已选项，再选择其他 Skill。";
                return;
              }
              if (!task.skills.includes(skill)) task.skills.push(skill);
            } else {
              task.skills = task.skills.filter(item => item !== skill);
            }
            updatePicker();
            updateViews();
          });
        });
        picker.append(list, empty);
        const hint = element(
          "small",
          "最多选择 10 个 Skill。Agent 会根据任务目标自行决定是否调用以及调用顺序。",
          "agent-skill-picker-help muted"
        );
        hint.setAttribute("aria-live", "polite");
        picker.append(hint);

        function updatePicker() {
          const query = search.value.trim().toLocaleLowerCase();
          let visible = 0;
          visibleUnselected = [];
          for (const option of optionRows) {
            const matches = !query || (option.skill + " " + option.description).toLocaleLowerCase().includes(query);
            option.label.hidden = !matches;
            if (matches) {
              visible += 1;
              if (!task.skills.includes(option.skill)) visibleUnselected.push(option.skill);
            }
            option.checkbox.checked = task.skills.includes(option.skill);
          }
          empty.hidden = visible > 0;
          empty.textContent = skills.length ? "没有匹配的 Skill。" : "没有可用的 Skill。";
          count.textContent = "已选择 " + task.skills.length + " / 10";
          resultCount.textContent = "当前显示 " + visible + " 个";
          selectedItems.replaceChildren();
          if (!task.skills.length) {
            selectedItems.append(element("span", "尚未选择", "muted"));
          } else {
            for (const selected of task.skills) {
              const chip = element("span", undefined, "agent-skill-chip");
              chip.setAttribute("role", "listitem");
              chip.append(element("span", skills.includes(selected) ? selected : selected + "（不可用）"));
              const remove = button("×", "移除 " + selected, () => {
                task.skills = task.skills.filter(item => item !== selected);
                updatePicker();
                updateViews();
              });
              remove.classList.add("agent-skill-remove");
              chip.append(remove);
              selectedItems.append(chip);
            }
          }
          const exceedsLimit = task.skills.length + visibleUnselected.length > 10;
          selectVisible.disabled = visibleUnselected.length === 0 || exceedsLimit;
          selectVisible.title = exceedsLimit
            ? "当前结果超过剩余可选数量，请缩小搜索范围后再全选。"
            : "选择当前搜索结果中的全部未选 Skill";
          selectVisible.setAttribute("aria-label", selectVisible.title);
          clear.disabled = task.skills.length === 0;
          hint.textContent = exceedsLimit
            ? "当前搜索结果有 " + visibleUnselected.length + " 个未选 Skill，但只剩 " + (10 - task.skills.length) + " 个名额。请缩小搜索范围后再全选。"
            : "最多选择 10 个 Skill。Agent 会根据任务目标自行决定是否调用以及调用顺序。";
        }
        search.addEventListener("input", updatePicker);
        updatePicker();
        const skillField = element("fieldset", undefined, "field agent-skill-field");
        skillField.id = task.id + "-skills";
        skillField.append(element("legend", "允许 Agent 调用的 Skill"), picker);
        card.append(skillField);
        renderAgentIo(card, task);
        const prompt = input(task, "prompt", "textarea", 20000);
        prompt.placeholder = "描述目标，让 Agent 自主决定调用哪些 Skill 及其顺序";
        field(card, "任务目标", prompt, task.id + "-prompt");
        const outputFilesEditor = element("textarea");
        outputFilesEditor.rows = 2;
        outputFilesEditor.placeholder = "每行一个，例如 reports/agent-result.md 或 reports/*.md";
        outputFilesEditor.value = displayedOutputFiles(task).join("\n");
        outputFilesEditor.addEventListener("input", () => {
          task.output_files = extraOutputFiles(outputFilesEditor.value, {}, task);
          updateViews();
        });
        field(card, "输出文件（选填）", outputFilesEditor, task.id + "-outputs");
        const timeout = input(task, "timeout_seconds", "number");
        timeout.min = "1"; timeout.max = "86400"; timeout.step = "1"; timeout.placeholder = "不限制";
        field(card, "超时（秒，选填）", timeout, task.id + "-timeout");
      } else {
        field(card, "确认消息", input(task, "message", "textarea", 1000), task.id + "-message");
      }
      const candidates = tasks.filter(other => other.id !== task.id && (task.type !== "approval" || ["skill", "agent"].includes(other.type)));
      if (task.type === "approval") {
        const select = element("select");
        select.append(new Option("选择前置任务", ""));
        candidates.forEach(other => {
          const option = new Option(dependencyLabel(other), other.id);
          option.dataset.dependencyOption = other.id;
          select.append(option);
        });
        select.value = task.depends_on[0] || "";
        select.addEventListener("change", () => {
          task.depends_on = select.value ? [select.value] : [];
          reconcileBindings(tasks, skillDefinitions);
          refresh();
        });
        field(card, "前置任务", select, task.id + "-dependency");
      } else if (candidates.length) {
        const group = element("fieldset", undefined, "builder-dependencies");
        group.append(element("legend", "前置依赖（可多选）"));
        candidates.forEach(other => {
          const checkbox = element("input");
          checkbox.type = "checkbox";
          checkbox.checked = task.depends_on.includes(other.id);
          const label = element("label");
          const text = element("span", dependencyLabel(other));
          text.dataset.dependencyLabel = other.id;
          checkbox.addEventListener("change", () => {
            task.depends_on = checkbox.checked ? [...task.depends_on, other.id] : task.depends_on.filter(id => id !== other.id);
            reconcileBindings(tasks, skillDefinitions);
            refresh();
          });
          label.append(checkbox, text); group.append(label);
        });
        card.append(group);
      }
      cards.append(card);
    });
  }
  function updateDeletes() {
    tasks.forEach(task => {
      const btn = cards.querySelector('button[aria-label="删除 ' + task.id + '"]');
      if (btn) {
        btn.disabled = dependents(tasks, task.id).length > 0;
        btn.title = btn.disabled ? "请先解除其他节点对该 Task 的依赖" : "删除 " + task.id;
      }
    });
  }
  const NS = "http://www.w3.org/2000/svg";
  function svgNode(tag, attributes, text) {
    const node = document.createElementNS(NS, tag);
    for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, String(value));
    if (text !== undefined) node.textContent = text;
    return node;
  }
  function renderTopology() {
    graph.replaceChildren();
    graph.classList.toggle("is-empty", tasks.length === 0);
    const model = graphLayout(tasks);
    if (model.error || !tasks.length) {
      graph.append(element("p", model.error || "添加任务后显示依赖关系", model.error ? "error-text" : "muted"));
      return;
    }
    const {width,height,positions,edges,nodeWidth:W,nodeHeight:H,nodeHeights,nameLines}=model;
    const svg = svgNode("svg", {width, height, viewBox: "0 0 "+width+" "+height, role:"img", "aria-label":"Task 依赖拓扑"});
    const defs = svgNode("defs", {});
    const marker = svgNode("marker", {id:"builder-arrow",markerWidth:8,markerHeight:8,refX:7,refY:4,orient:"auto"});
    marker.append(svgNode("path",{d:"M0 0 L8 4 L0 8 Z",class:"graph-arrow"})); defs.append(marker); svg.append(defs);
    edges.forEach(edge => svg.append(svgNode("path",{d:edge.path,class:"graph-edge","marker-end":"url(#builder-arrow)"})));
    function short(text, length) {const chars=Array.from(text);return chars.length>length?chars.slice(0,length-1).join("")+"…":text;}
    tasks.forEach(task => {
      const {x,y}=positions.get(task.id);
      const g=svgNode("g", {});
      const title=taskName(task);
      const kind = task.type === "approval" ? "Approval" : task.type === "agent" ? "Agent Task" : task.skill || "Skill Task";
      const subtitle = title === task.id ? kind : task.id;
      const nodeHeight = nodeHeights.get(task.id) || H;
      const lines = nameLines.get(task.id) || [title];
      g.append(svgNode("title", {}, title + " · " + kind + " (" + task.id + ")"));
      g.append(svgNode("rect",{x,y,width:W,height:nodeHeight,rx:6,class:"graph-node "+task.type}));
      const nameText = svgNode("text",{x:x+W/2,y:y+25,"text-anchor":"middle",class:"graph-name"});
      lines.forEach((line,index) => nameText.append(svgNode("tspan",{x:x+W/2,dy:index===0?0:18},line)));
      g.append(nameText);
      g.append(svgNode("text",{x:x+W/2,y:y+nodeHeight-12,"text-anchor":"middle",class:"graph-kind "+task.type},subtitle));
      svg.append(g);
    });
    graph.append(svg);
  }
  function updateViews() {
    reconcileBindings(tasks, skillDefinitions);
    const json = serialize(tasks);
    get("workflow-tasks").value = json;
    const issue = validate(tasks, name.value, skills, scanned, skillDefinitions);
    const status = get("builder-validation");
    status.textContent = validationRequested && !saving ? issue : "";
    status.hidden = !status.textContent;
    save.textContent = saving ? "保存中…" : "保存";
    save.disabled = saving;
    get("builder-add-skill").classList.toggle("primary", tasks.length === 0);
    get("builder-add-skill").disabled = tasks.length >= MAX_TASKS;
    get("builder-add-skill").title = tasks.length >= MAX_TASKS ? "最多可添加 20 个任务" : "";
    get("builder-add-agent").disabled = tasks.length >= MAX_TASKS || !scanned || skills.length === 0;
    get("builder-add-agent").title = tasks.length >= MAX_TASKS ? "最多可添加 20 个任务" : !scanned ? "等待 Skill 列表加载" : !skills.length ? "暂无可用 Skill" : "";
    get("builder-add-approval").disabled = tasks.length >= MAX_TASKS || !tasks.some(t=>["skill", "agent"].includes(t.type));
    renderTopology();
  }
  function refresh() {
    const active = document.activeElement;
    const focusId = active && cards.contains(active) ? active.id : "";
    const selection = focusId && typeof active.selectionStart === "number"
      ? {start: active.selectionStart, end: active.selectionEnd, direction: active.selectionDirection}
      : null;
    renderCards();
    updateDeletes();
    updateViews();
    if (focusId) {
      const replacement = document.getElementById(focusId);
      if (replacement) {
        replacement.focus({preventScroll: true});
        if (selection && typeof replacement.setSelectionRange === "function") {
          try { replacement.setSelectionRange(selection.start, selection.end, selection.direction); } catch {}
        }
      }
    }
  }
  function add(type) {
    if (tasks.length >= MAX_TASKS || (type === "approval" && !tasks.some(t=>["skill", "agent"].includes(t.type)))) return;
    let id;
    do {
      id = "task-" + (++serial);
    } while (tasks.some(task => task.id === id));
    tasks.push(newTask(tasks, type, id));
    refresh();
  }
  async function scan() {
    try {
      const response = await fetch("/skills",{cache:"no-store"});
      const data=await response.json();
      if (!response.ok) throw new Error(typeof data.detail==="string"?data.detail:"Skill 扫描失败。");
      if (!Array.isArray(data.skills) || !data.skills.every(skill => typeof skill === "string")) throw new Error("Skill 扫描返回格式无效。");
      if (!Array.isArray(data.definitions)) throw new Error("Skill I/O 声明返回格式无效。");
      skills=data.skills;
      skillDefinitions=new Map(data.definitions.filter(item => item && typeof item.name === "string").map(item => [item.name, item]));
      scanned=true;
      reconcileBindings(tasks, skillDefinitions);
      scanStatus.textContent = skills.length ? "" : "暂无可用 Skill，请联系部署者。";
    } catch (err) {
      scanStatus.textContent=err instanceof TypeError?"Skill 列表加载失败，请刷新页面。":err.message;
    }
    scanStatus.hidden = !scanStatus.textContent;
    refresh();
  }
  name.addEventListener("input",updateViews);
  get("builder-add-skill").addEventListener("click",()=>add("skill"));
  get("builder-add-agent").addEventListener("click",()=>add("agent"));
  get("builder-add-approval").addEventListener("click",()=>add("approval"));
  form.addEventListener("submit",async event=>{
    event.preventDefault();
    if (saving) return;
    validationRequested = true;
    errorNode.hidden = true;
    reconcileBindings(tasks, skillDefinitions);
    if (validate(tasks,name.value,skills,scanned,skillDefinitions)) {
      updateViews();
      get("builder-validation").scrollIntoView({block:"center"});
      return;
    }
    validationRequested = false;
    saving=true; updateViews();
    // This form contains only text fields. Percent-encode UTF-8 explicitly instead
    // of relying on multipart field charset handling in the installed HTTP stack.
    const payload=new URLSearchParams(new FormData(form));
    controls.disabled=true;
    form.setAttribute("aria-busy","true");
    try {
      const response=await fetch(form.action,{method:"POST",body:payload,headers:{"Content-Type":"application/x-www-form-urlencoded;charset=UTF-8"}});
      if (!response.ok) {
        const data=await response.json().catch(()=>({}));
        throw new Error(typeof data.detail==="string"?data.detail:"保存失败，请检查输入后重试（HTTP "+response.status+"）。");
      }
      if (!response.redirected) throw new Error("未收到预期的保存结果，请先检查 Workflow 列表。");
      window.location.assign(response.url);
    } catch(err) {
      errorNode.textContent=err instanceof TypeError?"请求失败，请先检查 Workflow 列表，再决定是否重试。":err.message;
      errorNode.hidden=false;
      errorNode.scrollIntoView({block:"center"});
      saving=false;controls.disabled=false;form.removeAttribute("aria-busy");updateViews();
    }
  });
  refresh();
  scan();
})();
