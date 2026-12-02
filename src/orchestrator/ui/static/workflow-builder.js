/* One definition model; form, topology and JSON are derived views. */
(function () {
  "use strict";
  const MAX_TASKS = 20;
  const MAX_JSON = 30000;
  function newTask(tasks, type, id) {
    const prior = tasks.at(-1);
    const upstream = type === "approval" ? [...tasks].reverse().find(t => t.type === "skill") : prior;
    const common = {id, type, name: type === "approval" ? "人工确认" : "", depends_on: upstream ? [upstream.id] : []};
    return type === "approval" ? {...common, message: "请确认上游任务结果，是否继续？"} :
      {...common, skill: "", prompt: "", timeout_seconds: null};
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
  function validate(tasks, name, skills, scanned) {
    if (!name.trim() || name.trim().length > 120) return "请输入有效的 Workflow 名称。";
    if (!tasks.length || tasks.length > MAX_TASKS) return "请配置 1 到 20 个 Task。";
    const graph = topology(tasks);
    if (graph.error) return graph.error;
    if (!scanned) return "请先成功扫描 Skill 来源目录。";
    for (const task of tasks) {
      const label = task.name.trim() || task.id;
      if (task.name.trim().length > 120) return label + "：名称过长。";
      if (task.type === "approval") {
        if (task.depends_on.length !== 1 || !tasks.some(t => t.id === task.depends_on[0] && t.type === "skill"))
          return label + "：请选择一个前置 Skill Task。";
        if (task.message.length > 1000) return label + "：确认消息过长。";
      } else {
        if (!skills.includes(task.skill)) return label + "：请选择当前目录中可用的 Skill。";
        if (!task.prompt.trim() || task.prompt.trim().length > 20000) return label + "：请输入有效的 Prompt。";
        if (task.timeout_seconds !== null && (!Number.isInteger(task.timeout_seconds) || task.timeout_seconds < 1 || task.timeout_seconds > 86400))
          return label + "：超时须为 1–86400 秒的整数。";
      }
    }
    if (serialize(tasks).length > MAX_JSON) return "Task Definition 超过 30000 字符，请缩短输入。";
    return "";
  }
  function taskName(task) {
    return task.name.trim() || task.skill || task.id;
  }
  function dependencyLabel(task) {
    return taskName(task) + " (" + task.id + ")";
  }
  function serialize(tasks, pretty = false) {
    return JSON.stringify(tasks.map(task => {
      const common = {id: task.id, type: task.type, name: taskName(task), depends_on: [...task.depends_on]};
      return task.type === "approval" ? {...common, message: task.message} :
        {...common, skill: task.skill, agent: "trae", prompt: task.prompt.trim(), timeout_seconds: task.timeout_seconds};
    }), null, pretty ? 2 : 0);
  }

  function graphLayout(tasks) {
    const model = topology(tasks);
    if (model.error || !tasks.length) return model;
    const W = 176, H = 76, DX = 26, DY = 58, PAD = 18;
    const layerById = new Map();
    model.layers.forEach((layer, row) => layer.forEach(task => layerById.set(task.id, row)));
    const edges = tasks.flatMap(task => task.depends_on.map(id => ({
      from: id, to: task.id, long: layerById.get(task.id) - layerById.get(id) > 1,
    })));
    const sideWidth = edges.filter(edge => edge.long).length * 8;
    const innerWidth = Math.max(250, ...model.layers.map(layer => layer.length * (W+DX) - DX + PAD*2));
    const width = innerWidth + sideWidth;
    const height = model.layers.length * (H+DY) - DY + PAD*2;
    const positions = new Map();
    model.layers.forEach((layer, row) => layer.forEach((task, col) =>
      positions.set(task.id, {x:sideWidth+(innerWidth-(layer.length*(W+DX)-DX))/2+col*(W+DX), y:PAD+row*(H+DY)})));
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
      const y1=from.y+H, y2=to.y;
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
    return {layers:model.layers, width, height, positions, edges, nodeWidth:W, nodeHeight:H};
  }
  if (typeof module !== "undefined" && module.exports) {
    module.exports = {newTask, moveTask, dependents, topology, validate, serialize, graphLayout, dependencyLabel};
  }
  if (typeof document === "undefined") return;
  const get = id => document.getElementById(id);
  const form = get("workflow-form");
  if (!form) return;
  const cards = get("builder-cards"), graph = get("builder-graph"), name = get("workflow-name");
  const directory = get("builder-workspace"), scanStatus = get("builder-scan-status");
  const save = get("builder-save"), errorNode = get("builder-error"), controls = get("builder-controls");
  const tasks = [];
  let serial = 0, skills = [], scanned = false, request, saving = false, validationRequested = false;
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
  function renderCards() {
    cards.replaceChildren();
    if (!tasks.length) cards.append(element("p", "添加第一个 Skill Task 开始定义工作流。", "muted"));
    tasks.forEach((task, index) => {
      const card = element("article", undefined, "builder-card");
      card.dataset.type = task.type;
      const header = element("div", undefined, "builder-card-header");
      const title = element("strong", (index+1) + ". " + (taskName(task)));
      title.id = "title-" + task.id;
      header.append(title, element("span", task.type === "approval" ? "Approval" : "Skill", "tag"));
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
        skills.forEach(skill => select.append(new Option(skill, skill)));
        if (task.skill && !skills.includes(task.skill)) select.append(new Option(task.skill + "（当前目录不可用）", task.skill));
        select.value = task.skill;
        select.addEventListener("change", () => edit(task, "skill", select.value));
        field(card, "Skill", select, task.id + "-skill");
        field(card, "Prompt", input(task, "prompt", "textarea", 20000), task.id + "-prompt");
        const timeout = input(task, "timeout_seconds", "number");
        timeout.min = "1"; timeout.max = "86400"; timeout.step = "1"; timeout.placeholder = "不限制";
        field(card, "超时（秒，选填）", timeout, task.id + "-timeout");
      } else {
        field(card, "确认消息", input(task, "message", "textarea", 1000), task.id + "-message");
      }
      const candidates = tasks.filter(other => other.id !== task.id && (task.type !== "approval" || other.type === "skill"));
      if (task.type === "approval") {
        const select = element("select");
        select.append(new Option("选择前置 Skill Task", ""));
        candidates.forEach(other => {
          const option = new Option(dependencyLabel(other), other.id);
          option.dataset.dependencyOption = other.id;
          select.append(option);
        });
        select.value = task.depends_on[0] || "";
        select.addEventListener("change", () => {task.depends_on = select.value ? [select.value] : []; updateViews(); updateDeletes();});
        field(card, "前置 Skill Task", select, task.id + "-dependency");
      } else {
        const group = element("fieldset", undefined, "builder-dependencies");
        group.append(element("legend", "前置依赖（可多选）"));
        if (!candidates.length) group.append(element("small", "无其他节点", "muted"));
        candidates.forEach(other => {
          const checkbox = element("input");
          checkbox.type = "checkbox";
          checkbox.checked = task.depends_on.includes(other.id);
          const label = element("label");
          const text = element("span", dependencyLabel(other));
          text.dataset.dependencyLabel = other.id;
          checkbox.addEventListener("change", () => {
            task.depends_on = checkbox.checked ? [...task.depends_on, other.id] : task.depends_on.filter(id => id !== other.id);
            updateViews(); updateDeletes();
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
    const model = graphLayout(tasks);
    if (model.error || !tasks.length) {
      graph.append(element("p", model.error || "添加 Task 后显示依赖拓扑。", model.error ? "error-text" : "muted"));
      return;
    }
    const {width,height,positions,edges,nodeWidth:W,nodeHeight:H}=model;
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
      g.append(svgNode("title",{},title+" ("+task.id+")"));
      g.append(svgNode("rect",{x,y,width:W,height:H,rx:6,class:"graph-node "+task.type}));
      g.append(svgNode("text",{x:x+W/2,y:y+25,"text-anchor":"middle",class:"graph-name"},short(title,12)));
      g.append(svgNode("text",{x:x+W/2,y:y+45,"text-anchor":"middle",class:"graph-kind "+task.type},short(task.type==="approval"?"Approval":task.skill||"Skill Task",22)));
      g.append(svgNode("text",{x:x+W/2,y:y+62,"text-anchor":"middle",class:"graph-kind"},task.id));
      svg.append(g);
    });
    graph.append(svg);
  }
  function updateViews() {
    const json = serialize(tasks);
    get("workflow-tasks").value = json;
    get("builder-json-preview").value = serialize(tasks, true);
    const issue = validate(tasks, name.value, skills, scanned);
    const status = get("builder-validation");
    status.textContent = validationRequested && !saving ? issue : "";
    status.hidden = !status.textContent;
    save.textContent = saving ? "保存中…" : "保存";
    save.disabled = saving;
    get("builder-add-skill").disabled = tasks.length >= MAX_TASKS;
    get("builder-add-skill").title = tasks.length >= MAX_TASKS ? "最多 20 个 Task" : "";
    get("builder-add-approval").disabled = tasks.length >= MAX_TASKS || !tasks.some(t=>t.type==="skill");
    renderTopology();
  }
  function refresh() {renderCards(); updateDeletes(); updateViews();}
  function add(type) {
    if (tasks.length >= MAX_TASKS || (type === "approval" && !tasks.some(t=>t.type==="skill"))) return;
    tasks.push(newTask(tasks, type, "task-"+(++serial)));
    refresh();
  }
  async function scan() {
    if (saving) return;
    request?.abort();
    const current = new AbortController();
    request = current;
    const workspace = directory.value.trim();
    scanned = false; skills = []; scanStatus.hidden = false; scanStatus.textContent = "正在扫描 Skill…"; refresh();
    try {
      if (!workspace) throw new Error("请输入 Skill 来源目录。");
      const response = await fetch("/skills?"+new URLSearchParams({workspace}),{signal:current.signal,cache:"no-store"});
      const data=await response.json();
      if (current.signal.aborted) return;
      if (!response.ok) throw new Error(typeof data.detail==="string"?data.detail:"Skill 扫描失败。");
      if (directory.value.trim() !== workspace) return;
      if (!Array.isArray(data.skills) || !data.skills.every(skill => typeof skill === "string")) throw new Error("Skill 扫描返回格式无效。");
      directory.value = workspace;
      skills=data.skills; scanned=true;
      scanStatus.textContent=skills.length?"已发现 "+skills.length+" 个 Skill。":"未发现 Skill，请检查目录。";
    } catch (err) {
      if (current.signal.aborted) return;
      scanStatus.textContent=err instanceof TypeError?"扫描失败，请重试。":err.message;
    }
    refresh();
  }
  directory.addEventListener("input", () => {
    request?.abort(); scanned=false; skills=[]; scanStatus.textContent=""; scanStatus.hidden=true; refresh();
  });
  get("builder-scan").addEventListener("click",scan);
  name.addEventListener("input",updateViews);
  get("builder-add-skill").addEventListener("click",()=>add("skill"));
  get("builder-add-approval").addEventListener("click",()=>add("approval"));
  get("builder-copy").addEventListener("click",async()=>{
    const preview=get("builder-json-preview");
    try {await navigator.clipboard.writeText(preview.value);get("builder-copy-status").textContent="已复制。";}
    catch {preview.focus();preview.select();get("builder-copy-status").textContent="请按 Ctrl+C 或 Cmd+C 复制选中内容。";}
  });
  form.addEventListener("submit",async event=>{
    event.preventDefault();
    if (saving) return;
    validationRequested = true;
    errorNode.hidden = true;
    if (validate(tasks,name.value,skills,scanned)) {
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
        throw new Error(typeof data.detail==="string"?data.detail:"创建失败，请检查输入后重试（HTTP "+response.status+"）。");
      }
      if (!response.redirected) throw new Error("未收到预期的创建结果，请先检查 Workflow 列表。");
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
