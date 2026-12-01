import difflib
import hmac
import json
import os
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware

from orchestrator.storage import store


UI_DIR = Path(__file__).resolve().parents[1] / "ui"
CSRF = secrets.token_urlsafe(32)
REPOSITORY = os.environ.get("KESTRA_LITE_REPO")
WIKI_API = os.environ.get("KESTRA_LITE_WIKI_API")
STATUS = {
    "queued": "排队中", "running": "运行中", "succeeded": "已完成",
    "failed": "失败", "awaiting_review": "待审查", "waiting": "等待审查", "approved": "已批准",
}
RUN_STATES = ("queued", "running", "awaiting_review", "approved", "failed")
TABS = {
    "overview": "概览", "tasks": "执行记录", "logs": "日志", "outputs": "输入 / 输出", "review": "审查",
}


@asynccontextmanager
async def lifespan(app):
    store.initialize()
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])
app.mount("/static", StaticFiles(directory=UI_DIR / "static"), name="static")
templates = Jinja2Templates(directory=UI_DIR / "templates")
templates.env.globals.update(csrf=CSRF, statuses=STATUS, labels=store.LABELS)


def protect(token):
    if not hmac.compare_digest(token.encode(), CSRF.encode()):
        raise HTTPException(403, "表单已过期，请刷新页面。")


def redirect(run_id):
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


@app.get("/")
def index(request: Request, q: str = "", status: str = "", launch: bool = False):
    q = q.strip()[:160]
    status = status if status in RUN_STATES else ""
    days = [(datetime.now(timezone.utc).date() - timedelta(days=offset)).isoformat() for offset in range(6, -1, -1)]
    with store.connection() as db:
        runs = db.execute(
            """SELECT * FROM runs WHERE (? = '' OR status = ?)
               AND (? = '' OR instr(lower(topic), lower(?)) OR CAST(id AS TEXT) = ?)
               ORDER BY id DESC""",
            (status, status, q, q, q.removeprefix("#")),
        ).fetchall()
        activity = db.execute(
            """SELECT date(created_at) AS day, status, count(*) AS total FROM runs
               WHERE created_at >= ? GROUP BY day, status""",
            (days[0],),
        ).fetchall()
    by_day = {day: {key: 0 for key in RUN_STATES} for day in days}
    for item in activity:
        if item["day"] in by_day:
            by_day[item["day"]][item["status"]] = item["total"]
    peak = max(1, *(sum(counts.values()) for counts in by_day.values()))
    return templates.TemplateResponse(
        request=request, name="index.html", context={
            "runs": runs, "real_enabled": bool(REPOSITORY and WIKI_API),
            "q": q, "status": status, "run_states": RUN_STATES, "launch": launch,
            "activity": by_day, "peak": peak,
            "recent_total": sum(sum(counts.values()) for counts in by_day.values()),
        }
    )


@app.post("/runs")
def create(
    token: str = Form(max_length=128), mode: str = Form(max_length=8),
    topic: str = Form(max_length=160), ref: str = Form("HEAD", max_length=160),
):
    protect(token)
    if mode not in {"demo", "real"} or not topic.strip():
        raise HTTPException(422, "请提供有效的生成模式和文档主题。")
    if mode == "real" and not (REPOSITORY and WIKI_API):
        raise HTTPException(409, "请先在服务端配置仓库和 Wiki。")
    repo = str(Path(REPOSITORY).resolve()) if mode == "real" else None
    return redirect(store.create_run(mode, topic.strip(), ref.strip() or "HEAD", repo, WIKI_API if repo else None))


def tail_log(step_id):
    path = store.DATA / "logs" / f"{step_id}.log"
    try:
        with path.open("rb") as log:
            size = log.seek(0, 2)
            log.seek(max(0, size - 24000))
            return ("…\n" if size > 24000 else "") + log.read(24000).decode("utf-8", errors="replace")
    except FileNotFoundError:
        return ""


@app.get("/runs/{run_id}")
def detail(request: Request, run_id: int, step: int | None = None, version: int | None = None, tab: str = "overview"):
    tab = tab if tab in TABS else "overview"
    with store.connection() as db:
        db.execute("BEGIN")
        run = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if run is None:
            raise HTTPException(404, "找不到这次运行。")
        steps = db.execute("SELECT * FROM steps WHERE run_id = ? ORDER BY id", (run_id,)).fetchall()
        drafts = db.execute("SELECT * FROM drafts WHERE run_id = ? ORDER BY version", (run_id,)).fetchall()
        reviews = db.execute("SELECT * FROM reviews WHERE run_id = ? ORDER BY version", (run_id,)).fetchall()
    default_step = next((item for item in reversed(steps) if item["kind"] != "review"), steps[-1]) if tab == "logs" else steps[-1]
    selected = next((item for item in steps if item["id"] == step), default_step)
    latest_steps = {item["kind"]: item for item in steps}
    if latest_steps.get("generate") and latest_steps.get("review"):
        if latest_steps["review"]["draft_version"] < latest_steps["generate"]["draft_version"]:
            del latest_steps["review"]
    draft = next((item for item in drafts if item["version"] == version), drafts[-1] if drafts else None)
    diff = ""
    if draft and draft["version"] > 1:
        preceding = drafts[draft["version"] - 2]
        diff = "".join(difflib.unified_diff(
            preceding["body"].splitlines(keepends=True), draft["body"].splitlines(keepends=True),
            fromfile=f"v{preceding['version']}", tofile=f"v{draft['version']}",
        ))
    return templates.TemplateResponse(request=request, name="detail.html", context={
        "run": run, "steps": steps, "latest_steps": latest_steps, "active": selected, "draft": draft,
        "sources": json.loads(run["sources"]) if run["sources"] else [],
        "drafts": drafts, "reviews": reviews, "diff": diff, "log": tail_log(selected["id"]),
        "tab": tab, "tabs": TABS, "step_selected": step is not None,
    })


@app.post("/runs/{run_id}/review")
def review(
    run_id: int, token: str = Form(max_length=128), version: int = Form(ge=1),
    reviewer: str = Form(max_length=80), decision: str = Form(max_length=20),
    feedback: str = Form("", max_length=5000),
):
    protect(token)
    if decision not in {"approve", "revise"} or not reviewer.strip() or (decision == "revise" and not feedback.strip()):
        raise HTTPException(422, "请填写审查人。退回时需要写明修改意见。")
    try:
        store.review(run_id, version, reviewer.strip(), decision, feedback.strip())
    except store.Conflict as error:
        raise HTTPException(409, str(error)) from error
    return redirect(run_id)


@app.post("/runs/{run_id}/retry")
def retry(run_id: int, token: str = Form(max_length=128), step_id: int = Form(ge=1)):
    protect(token)
    try:
        store.retry(run_id, step_id)
    except store.Conflict as error:
        raise HTTPException(409, str(error)) from error
    return redirect(run_id)


@app.get("/runs/{run_id}/approved.md")
def download(run_id: int):
    with store.connection() as db:
        draft = db.execute(
            """SELECT d.body, d.version FROM runs r JOIN drafts d
               ON d.run_id = r.id AND d.version = r.approved_version WHERE r.id = ?""",
            (run_id,),
        ).fetchone()
    if draft is None:
        raise HTTPException(404, "还没有批准的文档。")
    return PlainTextResponse(draft["body"], headers={
        "Content-Disposition": f'attachment; filename="run-{run_id}-v{draft["version"]}.md"'
    })
