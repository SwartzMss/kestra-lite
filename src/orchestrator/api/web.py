import hmac
import json
import re
import secrets
import shutil
import tempfile
from contextlib import asynccontextmanager
from io import StringIO
from pathlib import Path
from urllib.parse import urlencode

from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markdown_it import MarkdownIt
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from orchestrator import output_files, skill_lab, skill_review
from orchestrator.config import workspace_root
from orchestrator.skills import SkillNotFound, list_skill_definitions, list_skill_names, resolve_skill, validate_skills
from orchestrator.api.execution_view import beijing_time, completed_duration, execution_overview, flow_view, phase_reporting_incomplete
from orchestrator.storage import store


UI_DIR = Path(__file__).resolve().parents[1] / "ui"
CSRF = secrets.token_urlsafe(32)
SKILL_REVIEW_PAGE_SIZE = 10
ARTIFACT_PREVIEW_LIMIT = 2 * 1024 * 1024
TEXT_PREVIEW_SUFFIXES = {
    ".txt", ".text", ".jsonl", ".ndjson", ".csv", ".tsv",
    ".yaml", ".yml", ".toml", ".xml", ".ini", ".log",
}
TEXT_PREVIEW_MEDIA_TYPES = {
    "application/jsonl", "application/ndjson", "application/x-ndjson",
    "application/toml", "application/xml", "application/yaml", "application/x-yaml",
}
JSON_PREVIEW_TOKEN = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"|[{}\[\],:]|[^\s{}\[\],:"]+')
MARKDOWN_RENDERER = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])


def _artifact_preview_kind(artifact):
    row = dict(artifact)
    suffixes = {
        Path(str(row.get("name") or "")).suffix.lower(),
        Path(str(row.get("path") or "")).suffix.lower(),
    }
    media_type = str(row.get("media_type") or "").split(";", 1)[0].strip().lower()
    if suffixes & {".md", ".markdown"} or media_type == "text/markdown":
        return "markdown"
    if ".json" in suffixes or media_type == "application/json" or media_type.endswith("+json"):
        return "json"
    if (suffixes & TEXT_PREVIEW_SUFFIXES or media_type.startswith("text/")
        or media_type in TEXT_PREVIEW_MEDIA_TYPES):
        return "text"
    return None


def _format_json_preview(content):
    try:
        json.loads(content, parse_int=str, parse_float=str)
    except (ValueError, RecursionError):
        return content

    # Keep the original tokens so numbers, escapes, and duplicate keys stay intact.
    output = StringIO()
    depth = 0
    previous = ""
    for match in JSON_PREVIEW_TOKEN.finditer(content):
        token = match.group()
        if token in ("}", "]"):
            depth -= 1
            if previous not in ("{", "["):
                output.write("\n" + "  " * depth)
        elif previous in ("{", "[", ","):
            output.write("\n" + "  " * depth)
        elif previous == ":":
            output.write(" ")
        output.write(token)
        if output.tell() > ARTIFACT_PREVIEW_LIMIT:
            return content
        if token in ("{", "["):
            depth += 1
        previous = token
    formatted = output.getvalue()
    return formatted if len(formatted.encode("utf-8")) <= ARTIFACT_PREVIEW_LIMIT else content


def _artifact_size_label(size):
    """Human-readable file size, using 1024-byte unit steps."""
    units = ("B", "KB", "MB", "GB", "TB", "PB", "EB")
    unit = 0
    value = size
    while value >= 1024 and unit < len(units) - 1:
        value /= 1024
        unit += 1
    if unit == 0:
        return f"{size} B"
    # Avoid rounding a value below the next unit threshold to 1024.
    if unit < len(units) - 1 and round(value, 2) >= 1024:
        value = 1023.99
    label = f"{value:.2f}".rstrip("0").rstrip(".")
    return f"{label} {units[unit]}"


def _artifacts_for_ui(artifacts):
    rows = []
    for artifact in artifacts:
        row = dict(artifact)
        row["preview_kind"] = _artifact_preview_kind(row)
        row["size_label"] = _artifact_size_label(row["size"])
        rows.append(row)
    return rows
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
    skill_lab.recover_interrupted_jobs()
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])
app.mount("/static", StaticFiles(directory=UI_DIR / "static"), name="static")
templates = Jinja2Templates(directory=UI_DIR / "templates")
templates.env.globals.update(csrf=CSRF, statuses=STATUS)
templates.env.filters["beijing_time"] = beijing_time
templates.env.filters["completed_duration"] = completed_duration


def protect(token):
    if not hmac.compare_digest(token.encode(), CSRF.encode()):
        raise HTTPException(403, "表单已过期，请刷新页面。")


def redirect_execution(execution_id, tab="flow"):
    return RedirectResponse(f"/executions/{execution_id}?tab={tab}", status_code=303)


def _event_rows(rows):
    result = []
    for row in rows:
        item = dict(row)
        item["payload"] = json.loads(item.pop("payload_json"))
        result.append(item)
    return result


@app.get("/")
def index(request: Request, q: str = "", status: str = ""):
    q = q.strip()[:160]
    status = status if status in RUN_STATES else ""
    executions = store.list_executions(q, status)
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "executions": executions,
            "deletable_states": store.DELETABLE_EXECUTION_STATES,
            "q": q,
            "status": status,
            "run_states": RUN_STATES,
        },
    )


@app.get("/skills")
def skills_for_workspace():
    return {"skills": list_skill_names(), "definitions": list_skill_definitions()}


@app.get("/skill-checks")
def skill_checks_page(
    request: Request, review_id: str = "", skill: str = "", q: str = "",
    view: str = "", review_page: int = 1,
):
    results = validate_skills()
    review = store.get_skill_review(review_id) if review_id else None
    if review:
        review.pop("skill_path", None)
    query = q.strip()
    visible_skills = [item for item in results if query.casefold() in item["name"].casefold()]
    if review:
        selected_name = review["skill_name"]
        selected = next((item for item in results if item["name"] == selected_name), None)
    else:
        selected = next((item for item in visible_skills if item["name"] == skill), None)
        selected = selected or next(iter(visible_skills), None)
        selected_name = selected["name"] if selected else ""
    show_reviews = bool(review) or view == "review"
    page_size = SKILL_REVIEW_PAGE_SIZE
    page = max(1, min(review_page, 1_000_000)) if show_reviews else 1
    review_history = store.list_skill_reviews(
        selected_name, limit=page_size + 1 if show_reviews else 1, offset=(page - 1) * page_size,
    ) if selected_name else []
    if show_reviews and review is None and review_history:
        review = review_history[0]
    return templates.TemplateResponse(
        request=request,
        name="skills.html",
        context={
            "skills": visible_skills,
            "selected": selected,
            "selected_name": selected_name,
            "query": query,
            "view": "review" if show_reviews else "checks",
            "total": len(results),
            "passed": sum(item["status"] == "passed" for item in results),
            "warnings": sum(item["status"] == "warning" for item in results),
            "failed": sum(item["status"] == "failed" for item in results),
            "review": review,
            "review_history": review_history[:page_size],
            "review_page": page,
            "has_more_reviews": len(review_history) > page_size,
            "csrf": CSRF,
        },
    )


@app.post("/skill-checks/{skill_name}/ai-review")
def start_skill_ai_review(skill_name: str, token: str = Form(max_length=128)):
    protect(token)
    try:
        definition = resolve_skill(skill_name)
        review_id = skill_review.start_review(skill_name, definition["path"])
    except SkillNotFound as error:
        raise HTTPException(404, "找不到指定 Skill。") from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return RedirectResponse(f"/skill-checks?review_id={review_id}", status_code=303)


@app.post("/skill-checks/reviews/{review_id}/delete")
def delete_skill_ai_review(
    review_id: str, token: str = Form(max_length=128), q: str = Form("", max_length=120),
):
    protect(token)
    review = store.get_skill_review(review_id)
    if review is None or review["skill_name"].startswith("skill-lab:"):
        raise HTTPException(404, "找不到已安装 Skill 的 AI 审查记录。")
    return _delete_installed_reviews(review["skill_name"], [review_id], q)


@app.post("/skill-checks/reviews/delete")
def delete_skill_ai_reviews(
    token: str = Form(max_length=128),
    skill_name: str = Form(max_length=80),
    review_ids: list[str] | None = Form(None),
    q: str = Form("", max_length=120),
):
    protect(token)
    if not review_ids or len(review_ids) > SKILL_REVIEW_PAGE_SIZE or any(not rid or len(rid) > 128 for rid in review_ids):
        raise HTTPException(422, "请选择本页要删除的审查报告。")
    return _delete_installed_reviews(skill_name, list(dict.fromkeys(review_ids)), q)


def _delete_installed_reviews(skill_name, ids, query):
    if skill_name.casefold().startswith("skill-lab:"):
        raise HTTPException(404, "找不到已安装 Skill 的 AI 审查记录。")
    for review_id in ids:
        review = store.get_skill_review(review_id)
        if not review or review["skill_name"] != skill_name:
            raise HTTPException(404, "所选报告中有记录已不存在或不属于当前 Skill。")
        if review["status"] not in {"succeeded", "failed"}:
            raise HTTPException(409, "请等待 AI 审查结束后再删除记录。")
    if not skill_review.cleanup_review_workspaces(ids):
        raise HTTPException(409, "暂时无法清理审查临时文件，请稍后重试。")
    if not store.delete_installed_skill_reviews(ids, skill_name):
        raise HTTPException(409, "审查记录已变化，请刷新历史列表。")
    params = urlencode({"skill": skill_name, "view": "review", "report": "history", "q": query})
    return RedirectResponse(f"/skill-checks?{params}", status_code=303)


@app.post("/skill-checks/{skill_name}/optimization-copy")
def create_skill_optimization_copy(
    skill_name: str, token: str = Form(max_length=128), review_id: str = Form(max_length=128),
):
    protect(token)
    review = store.get_skill_review(review_id)
    if not review or review["skill_name"] != skill_name or review["status"] != "succeeded":
        raise HTTPException(409, "请先对这个 Skill 完成 AI 审查，再创建优化副本。")
    try:
        session = skill_lab.import_installed_skill(skill_name, review)
    except SkillNotFound as error:
        raise HTTPException(404, "找不到指定 Skill。") from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    location = f"/skill-lab/{session['session_id']}"
    if session["package_type"] == "suite":
        location += "?" + urlencode({"skill": skill_name})
    return RedirectResponse(location, status_code=303)


@app.get("/api/skills/reviews/{review_id}")
def get_skill_ai_review(review_id: str):
    review = store.get_skill_review(review_id)
    if review is None:
        raise HTTPException(404, "找不到 AI Review 记录。")
    review.pop("skill_path", None)
    return review


@app.get("/api/skills/checks")
def skill_checks_api():
    return {"skills": validate_skills()}


@app.get("/skill-lab")
def skill_lab_page(request: Request):
    dashboard = skill_lab.get_dashboard()
    return templates.TemplateResponse(
        request=request,
        name="skill_lab.html",
        context={
            **dashboard,
            "session": None,
            "csrf": CSRF,
        },
    )


@app.post("/skill-lab/import")
async def import_skill_lab(
    token: str = Form(max_length=128),
    package: UploadFile = File(...),
):
    try:
        protect(token)
        data = await package.read(skill_lab.MAX_ARCHIVE_BYTES + 1)
        if len(data) > skill_lab.MAX_ARCHIVE_BYTES:
            raise HTTPException(413, "ZIP 文件过大，最大支持 20 MiB。")
        session = skill_lab.import_skill_zip(package.filename, data)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    finally:
        await package.close()
    return RedirectResponse(f"/skill-lab/{session['session_id']}", status_code=303)


@app.get("/skill-lab/{session_id}")
def skill_lab_session_page(request: Request, session_id: str):
    try:
        detail = skill_lab.get_session_detail(session_id)
    except (FileNotFoundError, ValueError) as error:
        raise HTTPException(404, str(error)) from error
    detail["csrf"] = CSRF
    detail["sessions"] = []
    return templates.TemplateResponse(
        request=request, name="skill_lab.html", context=detail,
    )


@app.post("/skill-lab/{session_id}/delete")
def delete_skill_lab_session(session_id: str, token: str = Form(max_length=128)):
    protect(token)
    try:
        skill_lab.delete_session(session_id)
    except FileNotFoundError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    return RedirectResponse("/skill-lab", status_code=303)


@app.post("/skill-lab/{session_id}/skills/{skill_name}/review")
def start_skill_lab_skill_review(
    session_id: str, skill_name: str, token: str = Form(max_length=128),
):
    protect(token)
    try:
        skill_lab.start_review(session_id, skill_name=skill_name)
    except FileNotFoundError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    params = urlencode({"skill": skill_name, "stage": "review"})
    return RedirectResponse(f"/skill-lab/{session_id}?{params}", status_code=303)


@app.post("/skill-lab/{session_id}/skills/{skill_id}/optimize")
def start_skill_lab_suite_optimization(
    session_id: str, skill_id: str, token: str = Form(max_length=128),
):
    protect(token)
    try:
        skill_lab.start_optimization(session_id, skill_id)
    except FileNotFoundError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    return RedirectResponse(
        f"/skill-lab/{session_id}#lab-suite-skill-{skill_id}-optimize", status_code=303,
    )


@app.post("/skill-lab/{session_id}/skills/{skill_id}/apply")
def apply_skill_lab_suite_optimization(
    session_id: str, skill_id: str, token: str = Form(max_length=128),
):
    protect(token)
    try:
        skill_lab.apply_optimization(session_id, skill_id)
    except FileNotFoundError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    return RedirectResponse(
        f"/skill-lab/{session_id}#lab-suite-skill-{skill_id}-optimize", status_code=303,
    )


@app.post("/skill-lab/{session_id}/review")
def start_skill_lab_review(session_id: str, token: str = Form(max_length=128)):
    protect(token)
    try:
        skill_lab.start_review(session_id)
    except FileNotFoundError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return RedirectResponse(f"/skill-lab/{session_id}", status_code=303)


@app.post("/skill-lab/{session_id}/optimize")
def start_skill_lab_optimization(session_id: str, token: str = Form(max_length=128)):
    protect(token)
    try:
        skill_lab.start_optimization(session_id)
    except FileNotFoundError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    return RedirectResponse(f"/skill-lab/{session_id}", status_code=303)


@app.post("/skill-lab/{session_id}/apply")
def apply_skill_lab_optimization(session_id: str, token: str = Form(max_length=128)):
    protect(token)
    try:
        skill_lab.apply_optimization(session_id)
    except FileNotFoundError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    return RedirectResponse(f"/skill-lab/{session_id}", status_code=303)


@app.get("/skill-lab/{session_id}/export")
def export_skill_lab_package(session_id: str):
    try:
        path, filename = skill_lab.export_skill_zip(session_id)
    except FileNotFoundError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return FileResponse(path, media_type="application/zip", filename=filename)


@app.get("/api/skill-lab/{session_id}")
def get_skill_lab_status(session_id: str):
    try:
        return skill_lab.get_session_status(session_id)
    except (FileNotFoundError, ValueError) as error:
        raise HTTPException(404, str(error)) from error


@app.get("/workflows")
def workflows(request: Request, create: bool = False):
    return templates.TemplateResponse(
        request=request,
        name="workflows.html",
        context={
            "workflows": [] if create else store.list_workflows(),
            "create": create,
        },
    )


@app.post("/workflows")
def create_workflow(
    token: str = Form(max_length=128),
    name: str = Form(max_length=120),
    tasks_json: str = Form(max_length=30000),
):
    protect(token)
    return _save_workflow(name, tasks_json)


@app.get("/workflows/{workflow_id}/edit")
def edit_workflow(request: Request, workflow_id: int):
    workflow = store.get_workflow(workflow_id)
    if workflow is None:
        raise HTTPException(404, "Workflow 不存在或已删除。")
    return templates.TemplateResponse(
        request=request,
        name="workflows.html",
        context={"create": False, "workflow": workflow,
                 "initial_tasks": json.loads(workflow["definition_json"])["tasks"]},
    )


@app.post("/workflows/{workflow_id}/edit")
def update_workflow(
    workflow_id: int,
    token: str = Form(max_length=128),
    name: str = Form(max_length=120),
    tasks_json: str = Form(max_length=30000),
):
    protect(token)
    return _save_workflow(name, tasks_json, workflow_id)


def _resolve_workflow_skills(tasks, *, attach_contracts=False):
    """Resolve every Skill referenced by a Workflow before saving or launching it."""
    for task in tasks:
        if not isinstance(task, dict):
            continue
        task_type = task.get("type", "skill")
        if task_type == "skill":
            skill = resolve_skill(task.get("skill"))
            if attach_contracts:
                # Skill contracts are authoritative; clients only submit explicit source bindings.
                task["skill_inputs"] = skill["inputs"]
                task["skill_outputs"] = skill["outputs"]
        elif task_type == "agent" and isinstance(task.get("skills"), list):
            for skill_name in task["skills"]:
                resolve_skill(skill_name)


def _save_workflow(name, tasks_json, workflow_id=None):
    try:
        raw_tasks = json.loads(tasks_json)
        if isinstance(raw_tasks, list):
            _resolve_workflow_skills(raw_tasks, attach_contracts=True)
        tasks = store.validate_workflow_tasks(raw_tasks)
        if workflow_id is None:
            store.create_workflow(name, tasks)
        else:
            store.update_workflow(workflow_id, name, tasks)
    except json.JSONDecodeError as error:
        raise HTTPException(422, f"Task JSON 格式错误：{error.msg}") from error
    except SkillNotFound as error:
        raise HTTPException(422, "所选 Skill 已不可用，请联系部署者检查配置。") from error
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return RedirectResponse("/workflows", status_code=303)


@app.get("/workflows/{workflow_id}/delete")
def confirm_delete_workflow(request: Request, workflow_id: int):
    workflow = store.get_workflow(workflow_id)
    if workflow is None:
        raise HTTPException(404, "Workflow 不存在或已删除。")
    return templates.TemplateResponse(
        request=request, name="delete_workflow.html", context={"workflow": workflow}
    )


@app.post("/workflows/{workflow_id}/delete")
def delete_workflow(workflow_id: int, token: str = Form(max_length=128)):
    protect(token)
    try:
        store.delete_workflow(workflow_id)
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    return RedirectResponse("/workflows", status_code=303)


@app.post("/workflows/{workflow_id}/executions")
def create_workflow_execution(
    workflow_id: int,
    token: str = Form(max_length=128),
):
    protect(token)
    workflow = store.get_workflow(workflow_id)
    if workflow is None:
        raise HTTPException(404, "Workflow 不存在。")
    managed = None
    execution_id = None
    try:
        definition = json.loads(workflow["definition_json"])
        tasks = store.validate_workflow_tasks(definition.get("tasks"))
        _resolve_workflow_skills(tasks)
        root = workspace_root(store.DATA)
        root.mkdir(parents=True, exist_ok=True)
        if root.is_symlink():
            raise OSError("Invalid workspace root")
        managed = Path(tempfile.mkdtemp(prefix="run-", dir=root.resolve(strict=True)))
        execution_id = store.create_workflow_execution(
            workflow_id, str(managed), sandbox_mode="workspace-write", managed_workspace=True,
        )
    except store.Conflict as error:
        raise HTTPException(404, str(error)) from error
    except SkillNotFound as error:
        raise HTTPException(422, "所选 Skill 已不可用，请联系部署者检查配置。") from error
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
    artifacts = _artifacts_for_ui(store.get_artifacts(execution_id))
    pending_input = None
    if execution["pending_input_json"]:
        try:
            pending_input = json.loads(execution["pending_input_json"])
        except (TypeError, ValueError):
            pending_input = None
    if pending_input and pending_input.get("kind") == "skill_interaction" and "turn_artifact_id" not in pending_input:
        # Older pending requests identify the generated copy by its archive path.
        filename = f"task-run-{pending_input['task_run_id']}-turn-{pending_input['turn']}.md"
        pending_input["turn_artifact_id"] = next(
            (row["id"] for row in artifacts if Path(row["path"]).name == filename), None
        )
    return templates.TemplateResponse(
        request=request,
        name="detail.html",
        context={
            "execution": execution,
            "task_runs": task_runs,
            "flow": flow_view(execution, task_runs, store.get_phase_confirmations(execution_id)) if tab == "flow" else None,
            "overview": execution_overview(execution, task_runs) if tab == "overview" else None,
            "reporting_incomplete": phase_reporting_incomplete(execution, task_runs),
            "events": events,
            "initial_has_more_events": initial_has_more_events,
            "artifacts": artifacts,
            "artifact_by_id": {artifact["id"]: artifact for artifact in artifacts},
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
    snapshot["artifacts"] = _artifacts_for_ui(snapshot["artifacts"])
    snapshot["reporting_incomplete"] = phase_reporting_incomplete(snapshot["execution"], snapshot["task_runs"])
    snapshot["execution"]["status_label"] = STATUS[snapshot["execution"]["status"]]
    snapshot["execution"].pop("workspace", None)
    snapshot["execution"].pop("scratch_path", None)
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
            root = Path(execution["workspace"]).resolve()
            source = Path(event.path or "").expanduser()
            if not source.is_absolute():
                source = Path(execution["workspace"]) / source
            try:
                source = source.resolve(strict=True)
                source.relative_to(root)
            except (OSError, RuntimeError, ValueError) as error:
                raise HTTPException(400, "Artifact 必须是工作目录内已存在的文件。") from error
            if not source.is_file():
                raise HTTPException(400, "Artifact 路径不是文件。")
            display_name = Path(event.name or source.name).name[:200]
            destination_dir = store.DATA / "artifacts" / str(execution_id)
            try:
                with output_files.archive_file(root, source, destination_dir, display_name) as record:
                    artifact_id = store.add_artifacts(execution_id, event.task_run_id, [record], explicit=True)[0]
            except output_files.FileTooLarge as error:
                raise HTTPException(413, str(error)) from error
            return {"accepted": True, "artifact_id": artifact_id}
        if event.event not in {
            "step_started", "step_completed", "step_failed",
            "skill_started", "skill_completed", "skill_failed",
            "log", "message",
        }:
            raise HTTPException(422, "不支持的 Agent event 类型。")
        task_run_id = store.record_agent_event(execution_id, payload)
        return {"accepted": True, "task_run_id": task_run_id}
    except store.Conflict as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


@app.get("/api/executions/{execution_id}/artifacts/{artifact_id}/preview")
def preview_artifact(execution_id: int, artifact_id: int):
    artifact = store.get_artifact(execution_id, artifact_id)
    if artifact is None:
        raise HTTPException(404, "找不到这个 Artifact。")
    path = Path(artifact["path"])
    if not path.is_file():
        raise HTTPException(404, "Artifact 文件已不存在。")
    kind = _artifact_preview_kind(artifact)
    if kind is None:
        raise HTTPException(415, "该文件类型暂不支持在线预览。")
    try:
        with path.open("rb") as source:
            raw = source.read(ARTIFACT_PREVIEW_LIMIT + 1)
    except OSError as error:
        raise HTTPException(404, "无法读取 Artifact 文件。") from error
    if len(raw) > ARTIFACT_PREVIEW_LIMIT:
        raise HTTPException(413, "文件超过在线预览大小限制，请下载后查看。")
    try:
        content = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError as error:
        raise HTTPException(415, "文件不是有效的 UTF-8 文本，无法在线预览。") from error
    if kind == "json":
        content = _format_json_preview(content)
    rendered = MARKDOWN_RENDERER.render(content) if kind == "markdown" else None
    return JSONResponse({"kind": kind, "content": content, "html": rendered})


@app.get("/executions/{execution_id}/artifacts/{artifact_id}")
def download_artifact(execution_id: int, artifact_id: int):
    artifact = store.get_artifact(execution_id, artifact_id)
    if artifact is None:
        raise HTTPException(404, "找不到这个 Artifact。")
    path = Path(artifact["path"])
    if not path.is_file():
        raise HTTPException(404, "Artifact 文件已不存在。")
    filename = artifact["name"]
    # Worker outputs have stable archive names; Agent uploads have a UUID prefix.
    if path.name == f"task-run-{artifact['task_run_id']}.md":
        filename = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", filename) + ".md"
    elif filename == "Final output" and re.fullmatch(r"final-output-attempt-\d+\.md", path.name):
        filename = "最终结果.md"
    else:
        filename = Path(filename).name
    return FileResponse(path, media_type=artifact["media_type"], filename=filename)


@app.post("/executions/{execution_id}/confirm")
def confirm_execution(
    execution_id: int,
    token: str = Form(max_length=128),
    decision: str = Form(max_length=20),
    response: str = Form(default="", max_length=8000),
    gate_task_run_id: int = Form(gt=0),
):
    protect(token)
    try:
        store.resume_execution(execution_id, decision, response, gate_task_run_id=gate_task_run_id)
    except store.Conflict as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return redirect_execution(execution_id)


@app.post("/executions/{execution_id}/reply")
def reply_skill(execution_id: int, token: str = Form(max_length=128),
                gate_task_run_id: int = Form(gt=0), request_id: str = Form(max_length=128),
                response: str = Form(max_length=8000)):
    protect(token)
    try:
        store.reply_skill_interaction(execution_id, gate_task_run_id, request_id, response)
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
