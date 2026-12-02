const {test}=require("node:test");
const assert=require("node:assert/strict");
const {newTask,moveTask,dependents,topology,validate,serialize}=require("../../src/orchestrator/ui/static/workflow-builder.js");
function example(){
  const tasks=[];
  const a=newTask(tasks,"skill","task-1"); Object.assign(a,{skill:"collect",prompt:"collect"});tasks.push(a);
  tasks.push(newTask(tasks,"approval","task-2"));
  const b=newTask(tasks,"skill","task-3"); Object.assign(b,{skill:"write",prompt:"write"});tasks.push(b);
  return tasks;
}
test("new tasks link by stable id and approval has no agent fields",()=>{
  const tasks=example();
  assert.deepEqual(tasks.map(t=>t.depends_on),[[],["task-1"],["task-2"]]);
  assert.equal(tasks[1].skill,undefined);
  assert.equal(validate(tasks,"test",["collect","write"],true),"");
  assert.deepEqual(JSON.parse(serialize(tasks)),tasks);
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
  assert.match(validate(tasks,"test",skills,false),/扫描/);
  assert.match(validate(tasks,"test",["collect"],true),/Skill/);
  tasks[1].depends_on=["task-3"]; tasks[2].depends_on=[]; assert.equal(validate(tasks,"test",skills,true),"");
  tasks[1].depends_on=[];assert.match(validate(tasks,"test",skills,true),/前置/);
  tasks[1].depends_on=["task-1"];tasks[0].timeout_seconds=0;assert.match(validate(tasks,"test",skills,true),/超时/);
  tasks[0].timeout_seconds=null;tasks[0].prompt="x".repeat(16000);tasks[2].prompt="y".repeat(16000);assert.match(validate(tasks,"test",skills,true),/30000/);
});
