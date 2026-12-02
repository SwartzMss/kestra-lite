import hmac
import json
import mimetypes
import re
import secrets
import shutil
import stat
import tempfile
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, Form, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from orchestrator.skills import SkillNotFound, list_skill_names, resolve_skill
from orchestrator.api.execution_view import beijing_time, execution_overview, flow_view, phase_reporting_incomplete
from orchestrator.storage import store


UI_DIR = Path(__file__).resolve().parents[1] / "ui"
DEFAULT_SKILL_PROMPT = "按照所选 Skill 的说明执行完整流程。"
CSRF = secrets.token_urlsafe(32)
STATUS = {
    "queued": "排队中",
    "blocked": "等待依赖",
    "running": "运行中",
    "awaiting_input": "等待人工确认",
    "waiting": "等待确认",
    "not_reported": "未上报",
    "cancelling": "取消中",
    "succeeded": "成功",
    "failed": "失败",
    "cancelled": "已取消",
}
RUN_STATES = ("queued", "running", "awaiting_input", "cancelling", "succeeded", "failed", "cancelled")
TABS = {
    "overview": "概览",
    "flow": "流程",
    "logs": "日志",
    "outputs": "产物",
}
FLOW_VIEW_ALIASES = {"steps": "flow", "gantt": "flow", "topology": "flow"}


class AgentEvent(BaseModel):
    event: str = Field(min_length=1, max_length=40)
    task_run_id: int = Field(gt=0)
    step_id: str | None = Field(default=None, max_length=120)
    phase_id: str | None = Field(default=None, max_length=80)
    name: str | None = Field(default=None, max_length=160)
    parent_step_id: str | None = Field(default=None, max_length=120)
    input_data: object | None = Field(default=None, alias="input")
    output: object | None = None
    error: str | None = Field(default=None, max_length=4000)
    message: str | None = Field(default=None, max_length=8000)
    level: str | None = Field(default="info", max_length=20)
    path: str | None = Field(default=None, max_length=2000)


@asynccontextmanager
async def lifespan(app):
    store.initialize()
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])
app.mount("/static", StaticFiles(directory=UI_DIR / "static"), name="static")
templates = Jinja2Templates(directory=UI_DIR / "templates")
templates.env.globals.update(csrf=CSRF, statuses=STATUS)
templates.env.filters["beijing_time"] = beijing_time


def protect(token):
    if not hmac.compare_digest(token.encode(), CSRF.encode()):
        raise HTTPException(403, "表单已过期，请刷新页面。")


def redirect_execution(execution_id, tab="flow"):
    return RedirectResponse(f"/executions/{execution_id}?tab={tab}", status_code=303)


def _resolve_workspace(workspace):
    try:
        working_dir = Path(workspace).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise HTTPException(422, "工作目录不存在或无法访问。") from error
    if not working_dir.is_dir():
        raise HTTPException(422, "工作目录必须是一个已存在的目录。")
    return str(working_dir)


def _skip_linked_skill_entries(directory, names):
    skipped = []
    for name in names:
        entry = (Path(directory) / name).lstat()
        if (
            name in {".git", "__pycache__"} or stat.S_ISLNK(entry.st_mode)
            or getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            skipped.append(name)
    return skipped


def _create_managed_workspace(skill):
    root = store.DATA / "workspaces"
    root.mkdir(parents=True, exist_ok=True)
    if root.resolve() != store.DATA.resolve() / "workspaces":
        raise OSError("工作区存储目录无法使用。")
    workspace = Path(tempfile.mkdtemp(prefix="run-", dir=root))
    try:
        shutil.copytree(
            Path(skill["path"]).parent,
            workspace / ".trae" / "skills" / skill["name"],
            ignore=_skip_linked_skill_entries,
        )
    except BaseException:
        shutil.rmtree(workspace, ignore_errors=True)
        raise
    return workspace


def _event_rows(rows):
    result = []
    for row in rows:
        item = dict(row)
        item["payload"] = json.loads(item.pop("payload_json"))
        result.append(item)
    return result


@app.get("/")
def index(request: Request, q: str = "", status: str = "", launch: bool = False, workspace: str = ""):
    q = q.strip()[:160]
    status = status if status in RUN_STATES else ""
    executions = store.list_executions(q, status)
    workspace = workspace or str(Path.cwd())
    skills = []
    workspace_error = ""
    if launch:
        try:
            workspace = _resolve_workspace(workspace)
            skills = list_skill_names(workspace)
        except HTTPException as error:
            workspace_error = error.detail
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "executions": executions,
            "deletable_states": store.DELETABLE_EXECUTION_STATES,
            "q": q,
            "status": status,
            "run_states": RUN_STATES,
            "launch": launch,
            "workspace_default": workspace,
            "workspace_error": workspace_error,
            "skills": skills,
        },
    )


@app.get("/skills")
def skills_for_workspace(workspace: Annotated[str, Query(min_length=1, max_length=2000)]):
    workspace = _resolve_workspace(workspace)
    return {"workspace": workspace, "skills": list_skill_names(workspace)}


@app.get("/workflows")
def workflows(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="workflows.html",
        context={
            "workflows": store.list_workflows(),
            "workspace_default": str(Path.cwd()),
        },
    )


@app.post("/workflows")
def create_workflow(
    token: str = Form(max_length=128),
    name: str = Form(max_length=120),
    tasks_json: str = Form(max_length=30000),
):
    protect(token)
    try:
        tasks = json.loads(tasks_json)
        store.create_workflow(name, tasks)
    except json.JSONDecodeError as error:
        raise HTTPException(422, f"Task JSON 格式错误：{error.msg}") from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return RedirectResponse("/workflows", status_code=303)


@app.post("/workflows/{workflow_id}/executions")
def create_workflow_execution(
    workflow_id: int,
    token: str = Form(max_length=128),
    workspace: str = Form(max_length=2000),
):
    protect(token)
    working_dir = _resolve_workspace(workspace)
    workflow = store.get_workflow(workflow_id)
    if workflow is None or workflow["agent"] != "workflow":
        raise HTTPException(404, "Workflow 不存在。")
    try:
        definition = json.loads(workflow["definition_json"])
        for task in definition.get("tasks", []):
            if task.get("type") != "approval":
                if task.get("type") == "skill":
                    resolve_skill(working_dir, task["skill"], parse_phases=False)
                else:
                    resolve_skill(working_dir, task["skill"])
        execution_id = store.create_workflow_execution(workflow_id, working_dir)
    except store.Conflict as error:
        raise HTTPException(404, str(error)) from error
    except SkillNotFound as error:
        raise HTTPException(422, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return redirect_execution(execution_id)


@app.post("/executions")
def create_execution(
    token: str = Form(max_length=128),
    skill_name: str = Form(max_length=80),
    workspace: str = Form(max_length=2000),
    prompt: str = Form(default="", max_length=20000),
    workspace_mode: Annotated[str, Form()] = "new",
):
    protect(token)
    skill_name = skill_name.strip()
    prompt = prompt.strip() or DEFAULT_SKILL_PROMPT
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", skill_name):
        raise HTTPException(422, "Skill 名称只允许字母、数字、点、下划线和连字符。")
    if workspace_mode != "new" and workspace_mode not in store.SANDBOX_MODES:
        raise HTTPException(422, "不支持的工作区权限。")
    working_dir = _resolve_workspace(workspace)
    managed = None
    execution_id = None
    try:
        skill = resolve_skill(working_dir, skill_name)
        if workspace_mode != "new" and any(phase.get("output_file") for phase in skill["phases"]):
            raise HTTPException(422, "这个 Skill 需要选择「新建工作区」，由 Worker 保存阶段文件。")
        if workspace_mode == "new":
            managed = _create_managed_workspace(skill)
            working_dir = str(managed)
        execution_id = store.create_execution(
            skill_name, prompt, working_dir, "trae",
            sandbox_mode="workspace-write" if managed else workspace_mode,
            managed_workspace=managed is not None,
        )
    except SkillNotFound as error:
        raise HTTPException(422, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except OSError as error:
        raise HTTPException(500, "无法准备新工作区。") from error
    finally:
        if managed is not None and execution_id is None:
            shutil.rmtree(managed, ignore_errors=True)
    return redirect_execution(execution_id)


@app.get("/executions/{execution_id}")
def execution_detail(
    request: Request,
    execution_id: int,
    tab: str = "overview",
):
    execution = store.get_execution(execution_id)
    if execution is None:
        raise HTTPException(404, "找不到这次 Execution。")
    tab = FLOW_VIEW_ALIASES.get(tab, tab)
    tab = tab if tab in TABS else "overview"
    task_runs = store.get_task_runs(execution_id)
    event_rows = store.get_events(execution_id, limit=store.EVENT_PAGE_SIZE + 1)
    initial_has_more_events = len(event_rows) > store.EVENT_PAGE_SIZE
    events = _event_rows(event_rows[:store.EVENT_PAGE_SIZE])
    artifacts = store.get_artifacts(execution_id)
    pending_input = None
    if execution["pending_input_json"]:
        try:
            pending_input = json.loads(execution["pending_input_json"])
        except (TypeError, ValueError):
            pending_input = None
    return templates.TemplateResponse(
        request=request,
        name="detail.html",
        context={
            "execution": execution,
            "task_runs": task_runs,
            "flow": flow_view(execution, task_runs, store.get_phase_confirmations(execution_id)) if tab == "flow" else None,
            "overview": execution_overview(execution, task_runs) if tab == "overview" else None,
            "task_input": execution["prompt"] if execution["prompt"] != DEFAULT_SKILL_PROMPT else "",
            "reporting_incomplete": phase_reporting_incomplete(execution, task_runs),
            "events": events,
            "initial_has_more_events": initial_has_more_events,
            "artifacts": artifacts,
            "pending_input": pending_input,
            "tab": tab,
            "tabs": TABS,
            "statuses": STATUS,
            "initial_event_id": events[-1]["id"] if events else 0,
        },
    )


@app.get("/api/executions/{execution_id}/snapshot")
def execution_snapshot(execution_id: int, after: int = 0, view: str = ""):
    snapshot = store.snapshot(execution_id, after)
    if snapshot is None:
        raise HTTPException(404, "找不到这次 Execution。")
    if FLOW_VIEW_ALIASES.get(view, view) == "flow":
        snapshot["flow_html"] = templates.get_template("execution_flow.html").render(
            execution=snapshot["execution"],
            flow=flow_view(snapshot["execution"], snapshot["task_runs"], store.get_phase_confirmations(execution_id)),
        )
    elif view == "overview":
        snapshot["overview"] = execution_overview(snapshot["execution"], snapshot["task_runs"])
    snapshot["events"] = _event_rows(snapshot["events"])
    snapshot["reporting_incomplete"] = phase_reporting_incomplete(snapshot["execution"], snapshot["task_runs"])
    snapshot["execution"]["status_label"] = STATUS[snapshot["execution"]["status"]]
    return JSONResponse(snapshot)


@app.post("/api/executions/{execution_id}/events")
def receive_agent_event(
    execution_id: int,
    event: AgentEvent,
    authorization: str | None = Header(default=None),
):
    token = authorization.removeprefix("Bearer ").strip() if authorization else ""
    if not store.authenticate_event(execution_id, token):
        raise HTTPException(401, "无效或已过期的 Execution event token。")
    payload = event.dict(by_alias=True, exclude_none=True)
    try:
        if event.event == "artifact":
            execution = store.get_execution(execution_id)
            if execution is None:
                raise HTTPException(404, "找不到这次 Execution。")
            if store.get_running_task_run(
                execution_id, event.task_run_id
            ) is None:
                raise HTTPException(409, "Artifact 必须关联当前运行中的 Workflow Task。")
            source = Path(event.path or "").expanduser()
            if not source.is_absolute():
                source = Path(execution["workspace"]) / source
            try:
                source = source.resolve(strict=True)
                source.relative_to(Path(execution["workspace"]).resolve())
            except (OSError, RuntimeError, ValueError) as error:
                raise HTTPException(400, "Artifact 必须是工作目录内已存在的文件。") from error
            if not source.is_file():
                raise HTTPException(400, "Artifact 路径不是文件。")
            if source.stat().st_size > 50 * 1024 * 1024:
                raise HTTPException(413, "单个 Artifact 不能超过 50 MiB。")
            display_name = Path(event.name or source.name).name[:200]
            destination_dir = store.DATA / "artifacts" / str(execution_id)
            destination_dir.mkdir(parents=True, exist_ok=True)
            destination = destination_dir / f"{uuid.uuid4().hex[:10]}-{display_name}"
            shutil.copy2(source, destination)
            media_type = mimetypes.guess_type(display_name)[0] or "application/octet-stream"
            try:
                artifact_id = store.add_artifact(
                    execution_id,
                    event.task_run_id,
                    display_name,
                    destination,
                    media_type,
                    destination.stat().st_size,
                )
            except Exception:
                destination.unlink(missing_ok=True)
                raise
            return {"accepted": True, "artifact_id": artifact_id}
        if event.event not in {
            "step_started", "step_completed", "step_failed",
            "phase_started", "phase_completed", "log", "message",
        }:
            raise HTTPException(422, "不支持的 Agent event 类型。")
        task_run_id = store.record_agent_event(execution_id, payload)
        return {"accepted": True, "task_run_id": task_run_id}
    except store.Conflict as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


@app.get("/executions/{execution_id}/artifacts/{artifact_id}")
def download_artifact(execution_id: int, artifact_id: int):
    artifact = store.get_artifact(execution_id, artifact_id)
    if artifact is None:
        raise HTTPException(404, "找不到这个 Artifact。")
    path = Path(artifact["path"])
    if not path.is_file():
        raise HTTPException(404, "Artifact 文件已不存在。")
    return FileResponse(
        path,
        media_type=artifact["media_type"],
        filename=artifact["name"],
    )


@app.post("/executions/{execution_id}/confirm")
def confirm_execution(
    execution_id: int,
    token: str = Form(max_length=128),
    decision: str = Form(max_length=20),
    response: str = Form(default="", max_length=8000),
):
    protect(token)
    try:
        store.resume_execution(execution_id, decision, response)
    except store.Conflict as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return redirect_execution(execution_id)


@app.post("/executions/{execution_id}/cancel")
def cancel_execution(
    execution_id: int,
    token: str = Form(max_length=128),
):
    protect(token)
    try:
        store.request_cancel_execution(execution_id)
    except store.Conflict as error:
        raise HTTPException(409, str(error)) from error
    return redirect_execution(execution_id)


@app.get("/executions/{execution_id}/delete")
def confirm_delete_execution(request: Request, execution_id: int):
    execution = store.get_execution(execution_id)
    try:
        store.check_execution_deletable(execution)
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    except store.Conflict as error:
        raise HTTPException(409, str(error)) from error
    return templates.TemplateResponse(
        request=request, name="delete_execution.html", context={"execution": execution}
    )


@app.post("/executions/{execution_id}/delete")
def delete_execution(execution_id: int, token: str = Form(max_length=128)):
    protect(token)
    try:
        store.delete_execution(execution_id)
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    except store.Conflict as error:
        raise HTTPException(409, str(error)) from error
    return RedirectResponse("/", status_code=303)


@app.post("/executions/{execution_id}/tasks/{task_run_id}/retry")
def retry_task_run(
    execution_id: int,
    task_run_id: int,
    token: str = Form(max_length=128),
):
    protect(token)
    try:
        store.retry_task_run(execution_id, task_run_id)
    except store.Conflict as error:
        raise HTTPException(409, str(error)) from error
    return redirect_execution(execution_id)


@app.post("/executions/{execution_id}/retry")
def retry_execution(
    execution_id: int,
    token: str = Form(max_length=128),
):
    protect(token)
    try:
        store.retry_execution(execution_id)
    except store.Conflict as error:
        raise HTTPException(409, str(error)) from error
    return redirect_execution(execution_id)
