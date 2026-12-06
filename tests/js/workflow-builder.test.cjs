const {test}=require("node:test");
const assert=require("node:assert/strict");
const {newTask,moveTask,dependents,ancestors,inputCandidates,reconcileBindings,topology,validate,serialize,graphLayout,dependencyLabel,declaredOutputPaths,displayedOutputFiles,extraOutputFiles}=require("../../src/orchestrator/ui/static/workflow-builder.js");
function example(){
  const tasks=[];
  const a=newTask(tasks,"skill","task-1"); Object.assign(a,{skill:"collect",prompt:"collect"});tasks.push(a);
  tasks.push(newTask(tasks,"approval","task-2"));
  const b=newTask(tasks,"skill","task-3"); Object.assign(b,{skill:"write",prompt:"write"});tasks.push(b);
  return tasks;
}
test("topology allocates enough width and height to show full Skill names",()=>{
  const tasks=[];
  const producer=newTask(tasks,"skill","task-1");
  Object.assign(producer,{skill:"kestra-io-producer"});
  const consumer=newTask(tasks,"skill","task-2");
  Object.assign(consumer,{skill:"kestra-io-consumer",depends_on:["task-1"]});
  tasks.push(producer,consumer);
  const graph=graphLayout(tasks);
  assert.ok(graph.nodeWidth > 176);
  assert.ok(graph.nodeHeights.get("task-1") >= graph.nodeHeight);
  assert.deepEqual(graph.nameLines.get("task-1"),["kestra-io-producer"]);
  assert.deepEqual(graph.nameLines.get("task-2"),["kestra-io-consumer"]);
  assert.ok(graph.positions.get("task-2").y > graph.positions.get("task-1").y);
});
test("declared Skill output paths appear in output files without losing named I/O contracts",()=>{
  const task=newTask([],"skill","producer");
  Object.assign(task,{skill:"kestra-io-producer",output_files:["*.xlsx"]});
  const contract={outputs:[
    {name:"findings",path:"io-demo/findings.csv"},
    {name:"summary",path:"reports/summary.json"},
    {name:"findings-copy",path:"io-demo/findings.csv"},
  ]};
  assert.deepEqual(declaredOutputPaths(contract,task),[
    "io-demo/findings.csv","reports/summary.json",
  ]);
  assert.deepEqual(displayedOutputFiles(task,contract),[
    "io-demo/findings.csv","reports/summary.json","*.xlsx",
  ]);
  assert.deepEqual(extraOutputFiles(
    "io-demo/findings.csv\nreports/summary.json\n*.xlsx\n*.xlsx",
    contract,task
  ),["*.xlsx"]);
  assert.deepEqual(JSON.parse(serialize([task]))[0].output_files,["*.xlsx"]);
});
test("legacy Skill output declarations are shown when definitions are not loaded",()=>{
  const task=newTask([],"skill","legacy");
  task.skill_outputs=[{name:"findings",path:"findings.csv"}];
  assert.deepEqual(displayedOutputFiles(task),["findings.csv"]);
});
test("reconcileBindings preserves multiple selected upstream sources for one input",()=>{
  const tasks=[];
  const a=newTask(tasks,"skill","source-a");Object.assign(a,{skill:"collect-a",skill_outputs:[{name:"findings",path:"a.json"}]});tasks.push(a);
  const b=newTask(tasks,"skill","source-b");Object.assign(b,{skill:"collect-b",skill_outputs:[{name:"findings",path:"b.json"}]});tasks.push(b);
  const consumer=newTask(tasks,"skill","report");Object.assign(consumer,{skill:"write",skill_inputs:[{name:"findings",required:false}],depends_on:["source-a","source-b"]});tasks.push(consumer);
  const definitions=new Map([["collect-a",{outputs:a.skill_outputs}],["collect-b",{outputs:b.skill_outputs}],["write",{inputs:consumer.skill_inputs}]]);
  consumer.input_bindings=[
    {input:"findings",from_task:"source-a",output:"findings"},
    {input:"findings",from_task:"source-b",output:"findings"},
  ];
  reconcileBindings(tasks,definitions);
  assert.equal(consumer.input_bindings.length,2);
  assert.deepEqual(consumer.input_bindings.map(item=>item.from_task),["source-a","source-b"]);
});
test("Agent Task selects a bounded Skill allowlist and serializes independently from Skill Task",()=>{
  const tasks=[];
  const agent=newTask(tasks,"agent","agent-1");
  Object.assign(agent,{
    name:"自主分析",
    skills:["collect","analyze","report"],
    prompt:"依次调用需要的 Skill 并生成报告。",
    output_files:["reports/*.md"],
  });
  tasks.push(agent);
  assert.equal(validate(tasks,"agent-poc",["collect","analyze","report"],true),"");
  const saved=JSON.parse(serialize(tasks))[0];
  assert.equal(saved.type,"agent");
  assert.deepEqual(saved.skills,["collect","analyze","report"]);
  assert.equal(saved.skill,undefined);
  assert.deepEqual(saved.output_files,["reports/*.md"]);
  assert.equal(saved.agent,"trae");
  assert.equal(saved.interactive,true);
  const approval=newTask(tasks,"approval","gate");
  assert.deepEqual(approval.depends_on,["agent-1"]);
});

test("Agent Task rejects an empty, duplicate or unavailable Skill allowlist",()=>{
  const tasks=[];
  const agent=newTask(tasks,"agent","agent-1");
  Object.assign(agent,{skills:[],prompt:"Run"});
  tasks.push(agent);
  assert.match(validate(tasks,"agent-poc",["collect"],true),/1 到 10/);
  agent.skills=["collect","collect"];
  assert.match(validate(tasks,"agent-poc",["collect"],true),/重复/);
  agent.skills=["missing"];
  assert.match(validate(tasks,"agent-poc",["collect"],true),/不可用/);
  agent.skills=["collect"];
  assert.match(validate(tasks,"agent-poc",["collect"],true,new Map([["collect",{error:"invalid frontmatter"}]])),/无法解析/);
  agent.skills=Array.from({length:11},(_,index)=>"skill-"+index);
  assert.match(validate(tasks,"agent-poc",agent.skills,true),/1 到 10/);
  agent.skills=["collect"];
  agent.prompt="";
  assert.match(validate(tasks,"agent-poc",["collect"],true),/任务目标/);
});


test("Agent Task I/O contracts use the same named binding engine as Skill Tasks",()=>{
  const tasks=[];
  const producer=newTask(tasks,"agent","agent-source");
  Object.assign(producer,{
    skills:["collect"],
    prompt:"Collect source material.",
    outputs:[{name:"analysis",path:"reports/analysis.md"}],
  });
  tasks.push(producer);
  const consumer=newTask(tasks,"agent","agent-consumer");
  Object.assign(consumer,{
    skills:["report"],
    prompt:"Create the final report.",
    inputs:[{name:"analysis",required:true}],
  });
  tasks.push(consumer);
  reconcileBindings(tasks,new Map());
  assert.deepEqual(consumer.input_bindings,[
    {input:"analysis",from_task:"agent-source",output:"analysis"},
  ]);
  assert.equal(validate(tasks,"agent-io",["collect","report"],true),"");
  const saved=JSON.parse(serialize(tasks));
  assert.deepEqual(saved[0].outputs,producer.outputs);
  assert.deepEqual(saved[1].inputs,consumer.inputs);
  assert.deepEqual(saved[1].input_bindings,consumer.input_bindings);
});

test("Agent outputs are candidates for Skill inputs and declared files are excluded from extra patterns",()=>{
  const tasks=[];
  const producer=newTask(tasks,"agent","agent-source");
  Object.assign(producer,{
    skills:["collect"],prompt:"Collect.",
    outputs:[{name:"findings",path:"reports/findings.json"}],
    output_files:["reports/*.log"],
  });
  const consumer=newTask(tasks,"skill","skill-consumer");
  Object.assign(consumer,{skill:"report",skill_inputs:[{name:"findings",required:true}],depends_on:["agent-source"]});
  tasks.push(producer,consumer);
  const definitions=new Map([["report",{inputs:consumer.skill_inputs}]]);
  assert.deepEqual(inputCandidates(tasks,consumer,"findings",definitions),[
    {input:"findings",from_task:"agent-source",output:"findings"},
  ]);
  assert.deepEqual(displayedOutputFiles(producer),["reports/findings.json","reports/*.log"]);
  assert.deepEqual(extraOutputFiles("reports/findings.json\nreports/*.log",{},producer),["reports/*.log"]);
  reconcileBindings(tasks,definitions);
  assert.equal(validate(tasks,"agent-to-skill",["collect","report"],true,definitions),"");
});

test("Agent I/O validation rejects missing required sources and overlapping output paths",()=>{
  const tasks=[];
  const agent=newTask(tasks,"agent","agent-1");
  Object.assign(agent,{
    skills:["collect"],prompt:"Analyze.",
    inputs:[{name:"source",required:true}],
    outputs:[
      {name:"first",path:"reports"},
      {name:"second",path:"reports/result.md"},
    ],
  });
  tasks.push(agent);
  assert.match(validate(tasks,"agent-io",["collect"],true),/路径冲突/);
  agent.outputs=[{name:"first",path:"reports/result.md"}];
  assert.match(validate(tasks,"agent-io",["collect"],true),/没有匹配的前置输出/);
});
test("new tasks link by stable id and approval has no agent fields",()=>{
  const tasks=example();
  assert.deepEqual(tasks.map(t=>t.depends_on),[[],["task-1"],["task-2"]]);
  assert.equal(tasks[1].skill,undefined);
  assert.equal(validate(tasks,"test",["collect","write"],true),"");
  const saved=JSON.parse(serialize(tasks));
  assert.equal(saved[0].name,"collect");
  assert.equal(saved[0].agent,"trae");
  assert.deepEqual(saved,JSON.parse(serialize(tasks,true)));
});
test("all Skill Tasks use multi-turn interaction without a mode selector",()=>{
  const tasks=example();
  const saved=JSON.parse(serialize(tasks));
  assert.equal(saved[0].interactive,true);
  assert.equal(saved[1].interactive,undefined);
  assert.equal(saved[2].interactive,true);
  assert.equal(newTask([], "skill", "fresh").interactive,true);
  assert.equal(newTask([], "approval", "gate").interactive,undefined);
});
test("move preserves ids and edges; referenced nodes cannot be removed",()=>{
  const tasks=example(), edges=new Map(tasks.map(t=>[t.id,t.depends_on]));
  assert.equal(moveTask(tasks,2,-1),true);
  assert.deepEqual(tasks.map(t=>t.depends_on),tasks.map(t=>edges.get(t.id)));
  assert.deepEqual(dependents(tasks,"task-1").map(t=>t.id),["task-2"]);
  assert.deepEqual(topology(tasks).layers.map(l=>l.map(t=>t.id)),[["task-1"],["task-2"],["task-3"]]);
});
test("DAG layers handle fan-out and join; cycles and dangling edges rejected",()=>{
  const tasks=example();
  tasks[2].depends_on=["task-1"];
  const c=newTask(tasks,"skill","task-4"); c.depends_on=["task-2","task-3"];tasks.push(c);
  assert.deepEqual(topology(tasks).layers.map(l=>l.map(t=>t.id)),[["task-1"],["task-2","task-3"],["task-4"]]);
  tasks[0].depends_on=["task-4"];assert.match(topology(tasks).error,/循环/);
  tasks[0].depends_on=["missing"];assert.match(topology(tasks).error,/未定义/);
});
test("validation guards unavailable skills, bad approval, timeout and payload limit",()=>{
  const tasks=example(), skills=["collect","write"];
  assert.match(validate(tasks,"test",skills,false),/尚未加载/);
  assert.match(validate(tasks,"test",["collect"],true),/Skill/);
  tasks[1].depends_on=["task-3"]; tasks[2].depends_on=[]; assert.equal(validate(tasks,"test",skills,true),"");
  tasks[1].depends_on=[];assert.match(validate(tasks,"test",skills,true),/前置/);
  tasks[1].depends_on=["task-1"];tasks[0].timeout_seconds=0;assert.match(validate(tasks,"test",skills,true),/超时/);
  tasks[0].timeout_seconds=null;tasks[0].prompt="x".repeat(16000);tasks[2].prompt="y".repeat(16000);assert.match(validate(tasks,"test",skills,true),/30000/);
});

test("blank names use Skill name; duplicate names have stable dependency labels",()=>{
  const tasks=example();
  tasks[0].name="  ";
  tasks[2].name="collect";
  assert.equal(validate(tasks,"test",["collect","write"],true),"");
  assert.equal(JSON.parse(serialize(tasks))[0].name,"collect");
  assert.notEqual(dependencyLabel(tasks[0]),dependencyLabel(tasks[2]));
  assert.equal(dependencyLabel(tasks[0]),"collect (task-1)");
});

test("named inputs auto-bind one matching upstream output",()=>{
  const tasks=[];
  const a=newTask(tasks,"skill","collect"); Object.assign(a,{skill:"collect"}); tasks.push(a);
  const b=newTask(tasks,"skill","report"); Object.assign(b,{skill:"report",depends_on:["collect"]}); tasks.push(b);
  const definitions=new Map([
    ["collect",{outputs:[{name:"findings"}]}],
    ["report",{inputs:[{name:"findings",required:true}]}],
  ]);
  reconcileBindings(tasks,definitions);
  assert.deepEqual(b.input_bindings,[{input:"findings",from_task:"collect",output:"findings"}]);
  assert.equal(validate(tasks,"test",["collect","report"],true,definitions),"");
  assert.deepEqual(JSON.parse(serialize(tasks))[1].input_bindings,b.input_bindings);
});
test("named input candidates include transitive dependencies and approved outputs",()=>{
  const tasks=[];
  const a=newTask(tasks,"skill","collect"); Object.assign(a,{skill:"collect"});
  const gate=newTask(tasks,"approval","approve");
  const b=newTask(tasks,"skill","summarize"); Object.assign(b,{skill:"summarize"});
  const c=newTask(tasks,"skill","report"); Object.assign(c,{skill:"report"});
  tasks.push(a,gate,b,c);
  gate.depends_on=["collect"];
  b.depends_on=["approve"];
  c.depends_on=["summarize"];
  const definitions=new Map([
    ["collect",{outputs:[{name:"findings"}]}],
    ["summarize",{outputs:[{name:"summary"}]}],
    ["report",{inputs:[{name:"findings",required:true},{name:"summary",required:true}]}],
  ]);
  assert.deepEqual(inputCandidates(tasks,c,"findings",definitions),[
    {input:"findings",from_task:"approve",output:"findings"},
    {input:"findings",from_task:"summarize",output:"summary"},
  ]);
  assert.deepEqual(inputCandidates(tasks,c,"summary",definitions),[
    {input:"summary",from_task:"approve",output:"findings"},
    {input:"summary",from_task:"summarize",output:"summary"},
  ]);
});
test("input candidates expose every declared upstream output for multi-select",()=>{
  const tasks=[];
  const source=newTask(tasks,"skill","source");Object.assign(source,{skill:"collect"});tasks.push(source);
  const consumer=newTask(tasks,"skill","consumer");Object.assign(consumer,{skill:"analyze",depends_on:["source"]});tasks.push(consumer);
  const definitions=new Map([
    ["collect",{outputs:[{name:"findings"},{name:"summary"},{name:"attachments"}]}],
    ["analyze",{inputs:[{name:"findings",required:false}]}],
  ]);
  assert.deepEqual(inputCandidates(tasks,consumer,"findings",definitions).map(item=>item.output),
    ["findings","summary","attachments"]);
});
test("Approval only proxies outputs from its direct Skill dependency",()=>{
  const tasks=[];
  const collect=newTask(tasks,"skill","collect"); Object.assign(collect,{skill:"collect"});
  const transform=newTask(tasks,"skill","transform"); Object.assign(transform,{skill:"transform",depends_on:["collect"]});
  const review=newTask(tasks,"approval","review"); review.depends_on=["transform"];
  const report=newTask(tasks,"skill","report"); Object.assign(report,{skill:"report",depends_on:["review"]});
  tasks.push(collect,transform,review,report);
  const definitions=new Map([
    ["collect",{outputs:[{name:"findings"}]}],
    ["transform",{outputs:[]}],
    ["report",{inputs:[{name:"findings",required:true}]}],
  ]);
  assert.deepEqual(inputCandidates(tasks,report,"findings",definitions),[
    {input:"findings",from_task:"collect",output:"findings"},
  ]);
});

test("parallel Approval gates remain distinct input candidates",()=>{
  const tasks=[];
  const collect=newTask(tasks,"skill","collect"); Object.assign(collect,{skill:"collect"});
  const reviewA=newTask(tasks,"approval","review-a"); reviewA.depends_on=["collect"];
  const reviewB=newTask(tasks,"approval","review-b"); reviewB.depends_on=["collect"];
  const report=newTask(tasks,"skill","report"); Object.assign(report,{skill:"report",depends_on:["review-a","review-b"]});
  tasks.push(collect,reviewA,reviewB,report);
  const definitions=new Map([
    ["collect",{outputs:[{name:"findings"}]}],
    ["report",{inputs:[{name:"findings",required:true}]}],
  ]);
  assert.deepEqual(inputCandidates(tasks,report,"findings",definitions),[
    {input:"findings",from_task:"review-a",output:"findings"},
    {input:"findings",from_task:"review-b",output:"findings"},
  ]);
  assert.match(validate(tasks,"test",["collect","report"],true,definitions),/至少选择一个/);
  report.input_bindings=[{input:"findings",from_task:"review-b",output:"findings"}];
  assert.equal(validate(tasks,"test",["collect","report"],true,definitions),"");
});

test("multiple matching outputs require an explicit source for required inputs",()=>{
  const tasks=[];
  const a=newTask(tasks,"skill","a"); Object.assign(a,{skill:"a"});
  const b=newTask(tasks,"skill","b"); Object.assign(b,{skill:"b"});
  const c=newTask(tasks,"skill","c"); Object.assign(c,{skill:"c"});
  c.depends_on=["a","b"]; tasks.push(a,b,c);
  const definitions=new Map([
    ["a",{outputs:[{name:"findings"}]}],
    ["b",{outputs:[{name:"findings"}]}],
    ["c",{inputs:[{name:"findings",required:true}]}],
  ]);
  assert.match(validate(tasks,"test",["a","b","c"],true,definitions),/至少选择一个/);
  c.input_bindings=[{input:"findings",from_task:"b",output:"findings"}];
  assert.equal(validate(tasks,"test",["a","b","c"],true,definitions),"");
});

test("optional named inputs can remain unbound without a unique source",()=>{
  const noSource=[];
  const standalone=newTask(noSource,"skill","report");
  Object.assign(standalone,{skill:"report"});
  noSource.push(standalone);
  const noSourceDefinitions=new Map([
    ["report",{inputs:[{name:"findings",required:false}]}],
  ]);
  assert.equal(validate(noSource,"test",["report"],true,noSourceDefinitions),"");

  const ambiguous=[];
  const a=newTask(ambiguous,"skill","source-a"); Object.assign(a,{skill:"source-a"});
  const b=newTask(ambiguous,"skill","source-b"); Object.assign(b,{skill:"source-b"});
  const report=newTask(ambiguous,"skill","report"); Object.assign(report,{skill:"report",depends_on:["source-a","source-b"]});
  ambiguous.push(a,b,report);
  const definitions=new Map([
    ["source-a",{outputs:[{name:"findings"}]}],
    ["source-b",{outputs:[{name:"findings"}]}],
    ["report",{inputs:[{name:"findings",required:false}]}],
  ]);
  assert.equal(validate(ambiguous,"test",["source-a","source-b","report"],true,definitions),"");
  assert.equal(report.input_bindings,undefined);
});

test("graph edges have distinct paths and long edges have distinct side lanes",()=>{
  const tasks=example();
  const d=newTask(tasks,"skill","task-4"); d.depends_on=["task-3","task-1","task-2"];tasks.push(d);
  const graph=graphLayout(tasks);
  assert.equal(graph.edges.length,5);
  assert.equal(new Set(graph.edges.map(e=>e.path)).size,5);
  const long=graph.edges.filter(e=>e.long);
  assert.equal(long.length,2);
  assert.notEqual(long[0].path.match(/ H([\d.]+)/)[1],long[1].path.match(/ H([\d.]+)/)[1]);
});
