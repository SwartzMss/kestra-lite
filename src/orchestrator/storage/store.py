import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
from contextlib import contextmanager
from pathlib import Path


DATA = Path(os.environ.get("KESTRA_LITE_DATA", ".kestra-lite")).resolve()
DB = DATA / "workbench.sqlite3"
TASK_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
MAX_EVENTS_PER_EXECUTION = 10000
EVENT_PRUNE_INTERVAL = 100
EVENT_PAGE_SIZE = 500
DELETABLE_EXECUTION_STATES = frozenset({"succeeded", "failed", "cancelled"})
SANDBOX_MODES = frozenset({"read-only", "workspace-write"})


SCHEMA = """
CREATE TABLE IF NOT EXISTS workflows (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    skill_name TEXT NOT NULL,
    agent TEXT NOT NULL,
    definition_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (skill_name, agent)
);
CREATE TABLE IF NOT EXISTS executions (
    id INTEGER PRIMARY KEY,
    workflow_id INTEGER NOT NULL REFERENCES workflows(id),
    workflow_name TEXT NOT NULL,
    skill_name TEXT NOT NULL,
    agent TEXT NOT NULL,
    workspace TEXT NOT NULL,
    sandbox_mode TEXT NOT NULL DEFAULT 'read-only',
    managed_workspace INTEGER NOT NULL DEFAULT 0,
    prompt TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    event_token_hash TEXT NOT NULL,
    output_text TEXT NOT NULL DEFAULT '',
    pending_input_json TEXT NOT NULL DEFAULT '',
    event_count INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    started_at TEXT,
    ended_at TEXT
);
CREATE TABLE IF NOT EXISTS task_runs (
    id INTEGER PRIMARY KEY,
    execution_id INTEGER NOT NULL REFERENCES executions(id),
    external_id TEXT NOT NULL,
    name TEXT NOT NULL,
    parent_id INTEGER REFERENCES task_runs(id),
    task_type TEXT NOT NULL DEFAULT 'agent_step',
    attempt INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL,
    input_json TEXT NOT NULL DEFAULT '{}',
    output_json TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT '',
    started_at TEXT,
    ended_at TEXT,
    reused_from_task_run_id INTEGER,
    UNIQUE (execution_id, external_id, attempt)
);
CREATE TABLE IF NOT EXISTS deleted_executions (
    id INTEGER PRIMARY KEY,
    cleanup_pending INTEGER NOT NULL DEFAULT 1,
    workspace_path TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS execution_events (
    id INTEGER PRIMARY KEY,
    execution_id INTEGER NOT NULL REFERENCES executions(id),
    task_run_id INTEGER REFERENCES task_runs(id),
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS artifacts (
    id INTEGER PRIMARY KEY,
    execution_id INTEGER NOT NULL REFERENCES executions(id),
    task_run_id INTEGER REFERENCES task_runs(id),
    name TEXT NOT NULL,
    path TEXT NOT NULL,
    media_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    size INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_executions_status_created
    ON executions(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_task_runs_execution
    ON task_runs(execution_id, id);
CREATE INDEX IF NOT EXISTS idx_execution_events_execution
    ON execution_events(execution_id, id);
CREATE INDEX IF NOT EXISTS idx_artifacts_execution
    ON artifacts(execution_id, id);
"""


class Conflict(Exception):
    pass


@contextmanager
def connection(write=False):
    db = sqlite3.connect(DB, timeout=15)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys = ON")
        if write:
            db.execute("BEGIN IMMEDIATE")
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def initialize():
    DATA.mkdir(parents=True, exist_ok=True)
    (DATA / "artifacts").mkdir(exist_ok=True)
    with connection() as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.executescript(SCHEMA)
    _migrate_task_run_reuse_metadata()
    _migrate_pending_input_metadata()
    _migrate_event_count()
    _migrate_execution_workspace()
    _migrate_legacy_executions()
    with connection() as db:
        pending_cleanup = db.execute(
            "SELECT id, workspace_path FROM deleted_executions WHERE cleanup_pending = 1"
        ).fetchall()
    for row in pending_cleanup:
        _purge_execution_files(row["id"], row["workspace_path"])


def _migrate_execution_workspace():
    with connection(write=True) as db:
        executions = {row["name"] for row in db.execute("PRAGMA table_info(executions)")}
        if "sandbox_mode" not in executions:
            db.execute("ALTER TABLE executions ADD COLUMN sandbox_mode TEXT NOT NULL DEFAULT 'read-only'")
        if "managed_workspace" not in executions:
            db.execute("ALTER TABLE executions ADD COLUMN managed_workspace INTEGER NOT NULL DEFAULT 0")
        deleted = {row["name"] for row in db.execute("PRAGMA table_info(deleted_executions)")}
        if "workspace_path" not in deleted:
            db.execute("ALTER TABLE deleted_executions ADD COLUMN workspace_path TEXT NOT NULL DEFAULT ''")


def _migrate_task_run_reuse_metadata():
    """Add metadata for Task Runs whose successful output is reused by a retry."""
    with connection(write=True) as db:
        columns = {
            row["name"] for row in db.execute("PRAGMA table_info(task_runs)")
        }
        if "reused_from_task_run_id" not in columns:
            db.execute(
                "ALTER TABLE task_runs ADD COLUMN reused_from_task_run_id INTEGER"
            )


def _migrate_legacy_executions():
    """Convert historical single-Agent Task Runs into one-Task Workflows."""
    with connection(write=True) as db:
        legacy = db.execute(
            """SELECT e.* FROM executions e
               WHERE NOT EXISTS (
                   SELECT 1 FROM task_runs t
                   WHERE t.execution_id = e.id AND t.external_id = '__workflow__'
               )"""
        ).fetchall()
        for execution in legacy:
            old_roots = db.execute(
                """SELECT * FROM task_runs WHERE execution_id = ?
                   AND external_id = '__agent__' ORDER BY attempt""",
                (execution["id"],),
            ).fetchall()
            if not old_roots:
                old_roots = [{
                    "id": None,
                    "attempt": 1,
                    "status": execution["status"],
                    "output_json": json.dumps(
                        {"text": execution["output_text"]}, ensure_ascii=False
                    ),
                    "error": execution["error"],
                    "started_at": execution["started_at"],
                    "ended_at": execution["ended_at"],
                }]

            for old_root in old_roots:
                if old_root["id"] is None:
                    root_id = db.execute(
                        """INSERT INTO task_runs
                           (execution_id, external_id, name, task_type, attempt,
                            status, output_json, error, started_at, ended_at)
                           VALUES (?, '__workflow__', 'Workflow', 'workflow', ?, ?, ?, ?, ?, ?)""",
                        (
                            execution["id"], old_root["attempt"], old_root["status"],
                            old_root["output_json"], old_root["error"],
                            old_root["started_at"], old_root["ended_at"],
                        ),
                    ).lastrowid
                else:
                    root_id = old_root["id"]
                    db.execute(
                        """UPDATE task_runs SET external_id = '__workflow__',
                           name = 'Workflow', task_type = 'workflow' WHERE id = ?""",
                        (root_id,),
                    )

                task = {
                    "id": "run",
                    "name": "执行 Skill",
                    "skill": execution["skill_name"],
                    "agent": execution["agent"],
                    "prompt": execution["prompt"],
                    "depends_on": [],
                }
                task_id = db.execute(
                    """INSERT INTO task_runs
                       (execution_id, external_id, name, parent_id, task_type, attempt,
                        status, input_json, output_json, error, started_at, ended_at)
                       VALUES (?, 'workflow:run', ?, ?, 'workflow_task', ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        execution["id"], task["name"], root_id, old_root["attempt"],
                        old_root["status"], json.dumps(task, ensure_ascii=False),
                        old_root["output_json"], old_root["error"],
                        old_root["started_at"], old_root["ended_at"],
                    ),
                ).lastrowid
                if old_root["id"] is not None:
                    db.execute(
                        """UPDATE task_runs SET parent_id = ?
                           WHERE execution_id = ? AND parent_id = ?
                           AND task_type = 'agent_step'""",
                        (task_id, execution["id"], root_id),
                    )

            _event(db, execution["id"], "execution.migrated", {
                "from": "single_agent_task",
                "to": "workflow_task",
            })




def _migrate_pending_input_metadata():
    """Add the persisted human-confirmation request to existing databases."""
    with connection(write=True) as db:
        columns = {
            row["name"] for row in db.execute("PRAGMA table_info(executions)")
        }
        if "pending_input_json" not in columns:
            db.execute(
                "ALTER TABLE executions ADD COLUMN pending_input_json TEXT NOT NULL DEFAULT ''"
            )


def _migrate_event_count():
    """Track per-Execution event volume so retention does not depend on global IDs."""
    with connection(write=True) as db:
        columns = {
            row["name"] for row in db.execute("PRAGMA table_info(executions)")
        }
        if "event_count" not in columns:
            db.execute(
                "ALTER TABLE executions ADD COLUMN event_count INTEGER NOT NULL DEFAULT 0"
            )
            db.execute(
                """UPDATE executions SET event_count = (
                       SELECT COUNT(*) FROM execution_events
                       WHERE execution_id = executions.id
                   )"""
            )
            over_limit = db.execute(
                "SELECT id FROM executions WHERE event_count > ?",
                (MAX_EVENTS_PER_EXECUTION,),
            ).fetchall()
            for execution in over_limit:
                db.execute(
                    """DELETE FROM execution_events
                       WHERE execution_id = ? AND id NOT IN (
                           SELECT id FROM execution_events
                           WHERE execution_id = ? ORDER BY id DESC LIMIT ?
                       )""",
                    (
                        execution["id"],
                        execution["id"],
                        MAX_EVENTS_PER_EXECUTION,
                    ),
                )


def _hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _event(db, execution_id, event_type, payload, task_run_id=None):
    event_id = db.execute(
        """INSERT INTO execution_events
           (execution_id, task_run_id, event_type, payload_json)
           VALUES (?, ?, ?, ?)""",
        (execution_id, task_run_id, event_type, json.dumps(payload, ensure_ascii=False)),
    ).lastrowid
    db.execute(
        "UPDATE executions SET event_count = event_count + 1 WHERE id = ?",
        (execution_id,),
    )
    event_count = db.execute(
        "SELECT event_count FROM executions WHERE id = ?",
        (execution_id,),
    ).fetchone()["event_count"]
    if event_count >= MAX_EVENTS_PER_EXECUTION and event_count % EVENT_PRUNE_INTERVAL == 0:
        keep = MAX_EVENTS_PER_EXECUTION - EVENT_PRUNE_INTERVAL
        db.execute(
            """DELETE FROM execution_events
               WHERE execution_id = ? AND id NOT IN (
                   SELECT id FROM execution_events
                   WHERE execution_id = ? ORDER BY id DESC LIMIT ?
               )""",
            (execution_id, execution_id, keep),
        )
    return event_id


def validate_workflow_tasks(tasks):
    if not isinstance(tasks, list) or not 1 <= len(tasks) <= 20:
        raise ValueError("Workflow 必须包含 1 到 20 个 Task。")

    normalized = []
    ids = set()
    for index, raw in enumerate(tasks):
        if not isinstance(raw, dict):
            raise ValueError(f"Task #{index + 1} 必须是 JSON 对象。")
        unknown_fields = set(raw) - {"id", "name", "skill", "agent", "prompt", "depends_on", "timeout_seconds", "type", "message"}
        if unknown_fields:
            raise ValueError(
                f"Task #{index + 1} 包含不支持的字段：{', '.join(sorted(unknown_fields))}"
            )
        raw_id = raw.get("id")
        if not isinstance(raw_id, str):
            raise ValueError(f"Task #{index + 1} 的 id 必须是字符串。")
        task_id = raw_id.strip()
        if not TASK_ID_PATTERN.fullmatch(task_id):
            raise ValueError(f"Task #{index + 1} 的 id 格式无效。")
        if task_id in ids:
            raise ValueError(f"Task id 重复：{task_id}")
        ids.add(task_id)

        kind = raw.get("type")
        if kind is not None and kind not in ("skill", "approval"):
            raise ValueError(f"Task '{task_id}' 的 type 必须是 skill 或 approval。")
        raw_name = raw.get("name") or task_id
        if kind == "approval":
            if set(raw) & {"skill", "agent", "prompt", "timeout_seconds"}:
                raise ValueError(f"Approval '{task_id}' 不接受 Agent 执行字段。")
            dependencies = raw.get("depends_on")
            message = raw.get("message", "请确认上游任务结果，是否继续？")
            if (not isinstance(raw_name, str) or not raw_name.strip() or len(raw_name.strip()) > 120
                or not isinstance(message, str) or len(message) > 1000
                or not isinstance(dependencies, list) or len(dependencies) != 1
                or not isinstance(dependencies[0], str) or dependencies[0] == task_id):
                raise ValueError(f"Approval '{task_id}' 必须依赖一个 Skill Task，名称和确认消息须有效。")
            normalized.append({"id": task_id, "name": raw_name.strip(), "type": "approval",
                               "depends_on": dependencies, "message": message})
            continue
        if "message" in raw:
            raise ValueError(f"Task '{task_id}' 的 message 仅用于 approval。")
        raw_skill = raw.get("skill")
        raw_agent = raw.get("agent", "trae")
        raw_prompt = raw.get("prompt")
        if not all(isinstance(value, str) for value in (raw_name, raw_skill, raw_agent, raw_prompt)):
            raise ValueError(f"Task '{task_id}' 的 name、skill、agent 和 prompt 必须是字符串。")
        name = raw_name.strip()
        skill = raw_skill.strip()
        agent = raw_agent.strip().lower()
        prompt = raw_prompt.strip()
        if not name or len(name) > 120:
            raise ValueError(f"Task '{task_id}' 的 name 长度必须为 1 到 120。")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", skill):
            raise ValueError(f"Task '{task_id}' 的 skill 名称格式无效。")
        if agent != "trae":
            raise ValueError(f"当前仅支持 trae Agent，Task '{task_id}' 使用了 {agent}。")
        if not prompt or len(prompt) > 20000:
            raise ValueError(f"Task '{task_id}' 的 prompt 长度必须为 1 到 20000。")
        depends_on = raw.get("depends_on", [])
        if (
            not isinstance(depends_on, list)
            or any(not isinstance(item, str) for item in depends_on)
            or len(depends_on) != len(set(depends_on))
        ):
            raise ValueError(f"Task '{task_id}' 的 depends_on 必须是无重复的字符串数组。")
        if task_id in depends_on:
            raise ValueError(f"Task '{task_id}' 不能依赖自身。")
        timeout_seconds = raw.get("timeout_seconds")
        if timeout_seconds is not None and (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, int)
            or not 1 <= timeout_seconds <= 86400
        ):
            raise ValueError(f"Task '{task_id}' 的 timeout_seconds 必须是 1 到 86400 的整数。")
        normalized.append({
            "id": task_id,
            "name": name,
            "skill": skill,
            "agent": agent,
            "prompt": prompt,
            "depends_on": depends_on,
            "timeout_seconds": timeout_seconds,
            **({"type": "skill"} if kind == "skill" else {}),
        })

    by_id = {task["id"]: task for task in normalized}
    for task in normalized:
        missing = [dependency for dependency in task["depends_on"] if dependency not in by_id]
        if missing:
            raise ValueError(
                f"Task '{task['id']}' 依赖不存在的 Task：{', '.join(missing)}"
            )

    for task in normalized:
        if task.get("type") == "approval" and by_id[task["depends_on"][0]].get("type") != "skill":
            raise ValueError("Approval 必须直接依赖显式 type=skill 的 Task。")

    completed = set()
    pending = set(by_id)
    while pending:
        ready = {
            task_id for task_id in pending
            if set(by_id[task_id]["depends_on"]).issubset(completed)
        }
        if not ready:
            raise ValueError("Workflow 存在循环依赖，无法形成 DAG。")
        completed.update(ready)
        pending.difference_update(ready)
    return normalized


def create_workflow(name, tasks):
    name = str(name).strip()
    if not name or len(name) > 120:
        raise ValueError("Workflow 名称长度必须为 1 到 120。")
    tasks = validate_workflow_tasks(tasks)
    slug = "workflow-" + secrets.token_hex(5)
    definition = {
        "type": "agent_dag",
        "version": 1,
        "tasks": tasks,
    }
    with connection(write=True) as db:
        workflow_id = db.execute(
            """INSERT INTO workflows (name, skill_name, agent, definition_json)
               VALUES (?, ?, 'workflow', ?)""",
            (name, slug, json.dumps(definition, ensure_ascii=False)),
        ).lastrowid
        return workflow_id


def _insert_execution(db, workflow, workspace, prompt, tasks, sandbox_mode="read-only", managed_workspace=False):
    workflow_id = workflow["id"]
    skill_name = workflow["name"]
    agent = workflow["agent"]
    execution_id = db.execute(
        """INSERT INTO executions
           (id, workflow_id, workflow_name, skill_name, agent, workspace, sandbox_mode,
            managed_workspace, prompt, event_token_hash)
           VALUES (MAX(
               COALESCE((SELECT MAX(id) FROM executions), 0),
               COALESCE((SELECT MAX(id) FROM deleted_executions), 0)
           ) + 1, ?, ?, ?, ?, ?, ?, ?, ?, '')""",
        (workflow_id, workflow["name"], skill_name, agent, workspace, sandbox_mode, managed_workspace, prompt),
    ).lastrowid
    root_id = db.execute(
        """INSERT INTO task_runs
           (execution_id, external_id, name, task_type, status)
           VALUES (?, '__workflow__', 'Workflow', 'workflow', 'queued')""",
        (execution_id,),
    ).lastrowid

    for task in tasks:
        task_status = "queued" if not task["depends_on"] else "blocked"
        db.execute(
            """INSERT INTO task_runs
               (execution_id, external_id, name, parent_id, task_type, attempt,
                status, input_json)
               VALUES (?, ?, ?, ?, 'workflow_task', 1, ?, ?)""",
            (
                execution_id,
                "workflow:" + task["id"],
                task["name"],
                root_id,
                task_status,
                json.dumps(task, ensure_ascii=False),
            ),
        )
    _event(db, execution_id, "execution.created", {
        "workflow": workflow["name"],
        "workspace": workspace,
        "task_count": len(tasks),
    })
    return execution_id


def create_execution(skill_name, prompt, workspace, agent="trae", *, sandbox_mode="read-only", managed_workspace=False):
    skill_name = str(skill_name).strip()
    prompt = str(prompt).strip()
    if not skill_name or not prompt:
        raise ValueError("Skill 名称和任务描述不能为空。")
    if agent != "trae":
        raise ValueError(f"当前仅支持 trae Agent，收到：{agent}")
    if sandbox_mode not in SANDBOX_MODES:
        raise ValueError("不支持的工作区权限。")

    task = {
        "id": "run",
        "name": "执行 Skill",
        "skill": skill_name,
        "agent": agent,
        "prompt": prompt,
        "depends_on": [],
        "timeout_seconds": None,
    }
    with connection(write=True) as db:
        workflow = db.execute(
            "SELECT * FROM workflows WHERE skill_name = ? AND agent = ?",
            (skill_name, agent),
        ).fetchone()
        if workflow is None:
            definition = {
                "type": "agent_skill",
                "version": 1,
                "tasks": [task],
            }
            workflow_id = db.execute(
                """INSERT INTO workflows (name, skill_name, agent, definition_json)
                   VALUES (?, ?, ?, ?)""",
                (skill_name, skill_name, agent, json.dumps(definition, ensure_ascii=False)),
            ).lastrowid
            workflow = db.execute(
                "SELECT * FROM workflows WHERE id = ?", (workflow_id,)
            ).fetchone()
        db.execute(
            "UPDATE workflows SET updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (workflow["id"],),
        )
        return _insert_execution(db, workflow, workspace, prompt, [task], sandbox_mode, managed_workspace)


def get_workflow(workflow_id):
    with connection() as db:
        return db.execute(
            "SELECT * FROM workflows WHERE id = ?", (workflow_id,)
        ).fetchone()


def create_workflow_execution(workflow_id, workspace):
    with connection(write=True) as db:
        workflow = db.execute(
            "SELECT * FROM workflows WHERE id = ? AND agent = 'workflow'",
            (workflow_id,),
        ).fetchone()
        if workflow is None:
            raise Conflict("Workflow 不存在。")
        definition = json.loads(workflow["definition_json"])
        tasks = validate_workflow_tasks(definition.get("tasks"))
        prompt = f"执行 Workflow：{workflow['name']}"
        return _insert_execution(db, workflow, workspace, prompt, tasks)


def claim():
    with connection(write=True) as db:
        while True:
            execution = db.execute(
                "SELECT * FROM executions WHERE status = 'queued' ORDER BY id LIMIT 1"
            ).fetchone()
            if execution is None:
                return None

            root = db.execute(
                """SELECT * FROM task_runs
                   WHERE execution_id = ? AND external_id = '__workflow__' AND status = 'queued'
                   ORDER BY attempt DESC LIMIT 1""",
                (execution["id"],),
            ).fetchone()
            if root is None:
                # Quarantine malformed queue records instead of letting one poison the Worker loop.
                error = "Queued Execution has no queued Workflow root Task Run."
                db.execute(
                    """UPDATE executions SET status = 'failed', error = ?,
                       ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now'), event_token_hash = ''
                       WHERE id = ? AND status = 'queued'""",
                    (error, execution["id"]),
                )
                db.execute(
                    """UPDATE task_runs SET status = 'failed', error = ?,
                       ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE execution_id = ?
                       AND status IN ('queued', 'blocked')""",
                    (error, execution["id"]),
                )
                _event(db, execution["id"], "execution.failed", {"error": error})
                continue

            token = secrets.token_urlsafe(32)
            claimed = db.execute(
                """UPDATE executions SET status = 'running', event_token_hash = ?,
                   started_at = COALESCE(started_at, STRFTIME('%Y-%m-%d %H:%M:%f', 'now')), error = ''
                   WHERE id = ? AND status = 'queued'""",
                (_hash_token(token), execution["id"]),
            )
            if claimed.rowcount != 1:
                # BEGIN IMMEDIATE serializes writers; keep the predicate as a state invariant.
                continue

            root_claimed = db.execute(
                """UPDATE task_runs SET status = 'running', started_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now')
                   WHERE id = ? AND status = 'queued'""",
                (root["id"],),
            )
            if root_claimed.rowcount != 1:
                error = "Queued Workflow root Task Run could not be claimed."
                db.execute(
                    """UPDATE executions SET status = 'failed', error = ?,
                       ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now'), event_token_hash = '' WHERE id = ?""",
                    (error, execution["id"]),
                )
                _event(db, execution["id"], "execution.failed", {"error": error})
                continue

            current = db.execute(
                "SELECT * FROM executions WHERE id = ?", (execution["id"],)
            ).fetchone()
            result = dict(current)
            result["event_token"] = token
            result["root_task_run_id"] = root["id"]
            result["workflow_attempt"] = root["attempt"]
            return result


def claim_next_task(execution_id):
    with connection(write=True) as db:
        execution = db.execute(
            "SELECT status FROM executions WHERE id = ?", (execution_id,)
        ).fetchone()
        if execution is None or execution["status"] != "running":
            return None
        root = db.execute(
            """SELECT * FROM task_runs WHERE execution_id = ?
               AND external_id = '__workflow__' AND status = 'running'
               ORDER BY attempt DESC LIMIT 1""",
            (execution_id,),
        ).fetchone()
        if root is None:
            raise Conflict("Workflow root Task Run is not running.")
        rows = db.execute(
            """SELECT * FROM task_runs WHERE execution_id = ?
               AND task_type = 'workflow_task' AND attempt = ? ORDER BY id""",
            (execution_id, root["attempt"]),
        ).fetchall()
        by_external_id = {row["external_id"]: row for row in rows}

        for row in rows:
            if row["status"] != "blocked":
                continue
            definition = json.loads(row["input_json"])
            dependencies = [
                by_external_id.get("workflow:" + dependency)
                for dependency in definition["depends_on"]
            ]
            if any(dependency is None for dependency in dependencies):
                raise Conflict(f"Task '{definition['id']}' has a missing dependency.")
            if any(dependency["status"] in {"failed", "cancelled"} for dependency in dependencies):
                db.execute(
                    """UPDATE task_runs SET status = 'cancelled',
                       error = 'A dependency did not complete successfully.',
                       ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?""",
                    (row["id"],),
                )
                _event(db, execution_id, "task.cancelled", {
                    "task_id": definition["id"], "reason": "dependency_failed",
                }, row["id"])
            elif all(dependency["status"] == "succeeded" for dependency in dependencies):
                db.execute(
                    "UPDATE task_runs SET status = 'queued' WHERE id = ?",
                    (row["id"],),
                )

        ready = db.execute(
            """SELECT * FROM task_runs WHERE execution_id = ?
               AND task_type = 'workflow_task' AND attempt = ? AND status = 'queued'
               ORDER BY id LIMIT 1""",
            (execution_id, root["attempt"]),
        ).fetchone()
        if ready is None:
            return None
        db.execute(
            """UPDATE task_runs SET status = 'running', started_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now')
               WHERE id = ? AND status = 'queued'""",
            (ready["id"],),
        )
        _event(db, execution_id, "task.started", {
            "task_id": ready["external_id"].removeprefix("workflow:"),
            "name": ready["name"],
        }, ready["id"])
        claimed = db.execute(
            "SELECT * FROM task_runs WHERE id = ?", (ready["id"],)
        ).fetchone()
        result = dict(claimed)
        definition = json.loads(ready["input_json"])
        dependency_outputs = []
        for dependency_id in definition["depends_on"]:
            dependency = by_external_id["workflow:" + dependency_id]
            dependency_output = json.loads(dependency["output_json"])
            dependency_outputs.append({
                "task_id": dependency_id,
                "name": dependency["name"],
                "text": dependency_output.get("text", ""),
            })
        definition["dependency_outputs"] = dependency_outputs
        resume_state = json.loads(ready["output_json"] or "{}")
        definition["resume_context"] = resume_state.get("resume_context", "")
        definition["resume_from_phase"] = resume_state.get("resume_from_phase", "")
        definition["resume_action"] = resume_state.get("resume_action", "")
        definition["revision_feedback"] = resume_state.get("revision_feedback", "")
        result["definition"] = definition
        return result


def initialize_skill_phases(execution_id, task_run_id, phases):
    """Create visible phase rows before the Agent starts reporting progress."""
    if not phases:
        return
    with connection(write=True) as db:
        task = db.execute(
            """SELECT id, status, attempt FROM task_runs WHERE id = ?
               AND execution_id = ? AND task_type = 'workflow_task'""",
            (task_run_id, execution_id),
        ).fetchone()
        if task is None or task["status"] != "running":
            raise Conflict("Skill phases can only be initialized for a running Workflow Task.")
        for phase in phases:
            external_id = f"phase:{task_run_id}:{phase['id']}"
            db.execute(
                """INSERT INTO task_runs
                   (execution_id, external_id, name, parent_id, task_type, attempt,
                    status, input_json)
                   VALUES (?, ?, ?, ?, 'skill_phase', ?, 'queued', ?)
                   ON CONFLICT(execution_id, external_id, attempt) DO NOTHING""",
                (
                    execution_id,
                    external_id,
                    phase["name"],
                    task_run_id,
                    task["attempt"],
                    json.dumps(phase, ensure_ascii=False),
                ),
            )


def get_skill_phases(execution_id, task_run_id):
    with connection() as db:
        return db.execute(
            """SELECT * FROM task_runs WHERE execution_id = ? AND parent_id = ?
               AND task_type = 'skill_phase' ORDER BY id""",
            (execution_id, task_run_id),
        ).fetchall()


def has_pending_confirmation(execution_id, task_run_id):
    with connection() as db:
        row = db.execute(
            "SELECT pending_input_json FROM executions WHERE id = ?",
            (execution_id,),
        ).fetchone()
    if row is None or not row["pending_input_json"]:
        return False
    try:
        pending = json.loads(row["pending_input_json"])
    except (TypeError, ValueError):
        return False
    return pending.get("task_run_id") == task_run_id


def await_confirmation(execution_id, task_run_id):
    """Pause an Execution after its Agent reaches a declared confirmation gate."""
    with connection(write=True) as db:
        execution = db.execute(
            "SELECT status, pending_input_json FROM executions WHERE id = ?",
            (execution_id,),
        ).fetchone()
        if execution is None or execution["status"] != "running":
            raise Conflict("Execution is no longer running.")
        if not execution["pending_input_json"]:
            raise Conflict("No pending human confirmation was requested.")
        pending = json.loads(execution["pending_input_json"])
        if pending.get("task_run_id") != task_run_id:
            raise Conflict("The pending confirmation belongs to another Task Run.")
        task = db.execute(
            """SELECT parent_id, status FROM task_runs WHERE id = ?
               AND execution_id = ? AND task_type = 'workflow_task'""",
            (task_run_id, execution_id),
        ).fetchone()
        if task is None or task["status"] != "running":
            raise Conflict("The Workflow Task is no longer running.")
        root_id = task["parent_id"]
        root = db.execute(
            "SELECT status FROM task_runs WHERE id = ? AND execution_id = ?",
            (root_id, execution_id),
        ).fetchone()
        if root is None or root["status"] != "running":
            raise Conflict("Workflow root Task Run is no longer running.")

        resume_state = {
            "resume_context": json.dumps(pending.get("output", {}), ensure_ascii=False)[:12000],
            "resume_from_phase": pending["phase_id"],
            "resume_action": "approve",
        }
        db.execute(
            """UPDATE task_runs SET status = 'waiting', output_json = ?
               WHERE id = ? AND status = 'running'""",
            (json.dumps(resume_state, ensure_ascii=False), task_run_id),
        )
        db.execute(
            "UPDATE task_runs SET status = 'waiting' WHERE id = ? AND status = 'running'",
            (root_id,),
        )
        db.execute(
            """UPDATE executions SET status = 'awaiting_input', event_token_hash = ''
               WHERE id = ? AND status = 'running'""",
            (execution_id,),
        )
        _event(db, execution_id, "execution.awaiting_input", {
            "task_run_id": task_run_id,
            "phase_id": pending["phase_id"],
            "phase_name": pending["phase_name"],
            "message": pending["message"],
        }, task_run_id)
        return True


def pause_approval(execution_id, task_run_id):
    """Persist an independent approval gate atomically; no Agent is involved."""
    with connection(write=True) as db:
        execution = db.execute("SELECT status FROM executions WHERE id = ?", (execution_id,)).fetchone()
        task = db.execute("SELECT * FROM task_runs WHERE id = ? AND execution_id = ?",
                          (task_run_id, execution_id)).fetchone()
        if not execution or execution["status"] != "running" or not task or task["status"] != "running":
            raise Conflict("Approval is no longer running.")
        definition = json.loads(task["input_json"])
        if definition.get("type") != "approval":
            raise Conflict("Task is not an approval.")
        root = db.execute("SELECT * FROM task_runs WHERE id = ? AND status = 'running'",
                          (task["parent_id"],)).fetchone()
        upstream = db.execute(
            """SELECT * FROM task_runs WHERE parent_id = ? AND external_id = ? AND status = 'succeeded'""",
            (task["parent_id"], "workflow:" + definition["depends_on"][0]),
        ).fetchone()
        if not root or not upstream:
            raise Conflict("Approval dependency is not ready.")
        output = json.loads(upstream["output_json"] or "{}")
        pending = {
            "kind": "approval", "task_run_id": task_run_id,
            "phase_id": definition["id"], "phase_name": task["name"],
            "message": definition["message"], "output": output,
            "upstream_task_run_id": upstream["id"],
        }
        db.execute("UPDATE task_runs SET status = 'waiting' WHERE id IN (?, ?)", (task_run_id, root["id"]))
        db.execute("""UPDATE executions SET status = 'awaiting_input', pending_input_json = ?,
                   event_token_hash = '' WHERE id = ? AND status = 'running'""",
                   (json.dumps(pending, ensure_ascii=False), execution_id))
        _event(db, execution_id, "execution.awaiting_input", pending, task_run_id)


def _resume_approval(db, execution_id, pending, decision, response):
    task = db.execute("SELECT * FROM task_runs WHERE id = ? AND execution_id = ? AND status = 'waiting'",
                      (pending["task_run_id"], execution_id)).fetchone()
    if not task or json.loads(task["input_json"]).get("type") != "approval":
        raise Conflict("The paused approval no longer exists.")
    root = db.execute("SELECT * FROM task_runs WHERE id = ? AND status = 'waiting'",
                      (task["parent_id"],)).fetchone()
    upstream = db.execute("SELECT * FROM task_runs WHERE id = ? AND parent_id = ? AND status = 'succeeded'",
                          (pending["upstream_task_run_id"], task["parent_id"])).fetchone()
    if not root or not upstream:
        raise Conflict("The paused approval dependency no longer exists.")
    human_text = response or "已确认，无补充意见。"
    if decision == "approve":
        text = json.loads(upstream["output_json"]).get("text", "")
        result = {"text": text + "\n\n人工确认意见：" + human_text,
                  "decision": "approve", "response": human_text}
        db.execute("""UPDATE task_runs SET status = 'succeeded', output_json = ?,
                   ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?""",
                   (json.dumps(result, ensure_ascii=False), task["id"]))
        db.execute("UPDATE task_runs SET status = 'queued' WHERE id = ?", (root["id"],))
        next_attempt = root["attempt"]
    else:
        # A revision creates a new attempt so prior results and artifacts remain immutable.
        rows = db.execute("""SELECT * FROM task_runs WHERE parent_id = ?
                           AND task_type = 'workflow_task' ORDER BY id""", (root["id"],)).fetchall()
        by_id = {row["external_id"].removeprefix("workflow:"): row for row in rows}
        target = upstream["external_id"].removeprefix("workflow:")
        rerun = {target}
        rerun.update(key for key, row in by_id.items() if row["status"] != "succeeded")
        while True:
            expanded = rerun | {key for key, row in by_id.items()
                               if set(json.loads(row["input_json"])["depends_on"]) & rerun}
            if expanded == rerun:
                break
            rerun = expanded
        next_attempt = root["attempt"] + 1
        new_root = db.execute("""INSERT INTO task_runs
            (execution_id, external_id, name, task_type, attempt, status)
            VALUES (?, '__workflow__', 'Workflow', 'workflow', ?, 'queued')""",
            (execution_id, next_attempt)).lastrowid
        for key, row in by_id.items():
            definition = json.loads(row["input_json"])
            reusable = key not in rerun
            status = "succeeded" if reusable else ("queued" if all(dep not in rerun for dep in definition["depends_on"]) else "blocked")
            output = row["output_json"] if reusable else "{}"
            if key == target:
                old_text = json.loads(upstream["output_json"]).get("text", "")
                output = json.dumps({"revision_feedback": "上一版输出：\n" + old_text +
                                     "\n\n人工修改意见：\n" + human_text}, ensure_ascii=False)
            db.execute("""INSERT INTO task_runs
                (execution_id, external_id, name, parent_id, task_type, attempt, status,
                 input_json, output_json, started_at, ended_at, reused_from_task_run_id)
                VALUES (?, ?, ?, ?, 'workflow_task', ?, ?, ?, ?, ?, ?, ?)""",
                (execution_id, row["external_id"], row["name"], new_root, next_attempt,
                 status, row["input_json"], output, row["started_at"] if reusable else None,
                 row["ended_at"] if reusable else None, row["id"] if reusable else None))
        db.execute("""UPDATE task_runs SET status = 'cancelled', error = 'Returned for revision.',
                   ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now')
                   WHERE id = ? OR (parent_id = ? AND status IN ('waiting', 'queued', 'blocked'))""",
                   (root["id"], root["id"]))
    db.execute("""UPDATE executions SET status = 'queued', pending_input_json = '',
               error = '', event_token_hash = '' WHERE id = ? AND status = 'awaiting_input'""",
               (execution_id,))
    _event(db, execution_id, "approval.resolved", {"decision": decision, "response": human_text,
           "task_run_id": task["id"], "attempt": next_attempt}, task["id"])
    return True


def resume_execution(execution_id, decision, response=""):
    """Resume a paused Skill after a human approves or requests a revision."""
    if decision not in {"approve", "revise"}:
        raise ValueError("decision must be 'approve' or 'revise'.")
    response = str(response).strip()
    if len(response) > 8000:
        raise ValueError("Human response must not exceed 8000 characters.")
    if decision == "revise" and not response:
        raise ValueError("Please provide revision feedback before returning the phase.")

    with connection(write=True) as db:
        execution = db.execute(
            "SELECT status, pending_input_json FROM executions WHERE id = ?",
            (execution_id,),
        ).fetchone()
        if execution is None or execution["status"] != "awaiting_input":
            raise Conflict("Only an Execution awaiting human input can be resumed.")
        if not execution["pending_input_json"]:
            raise Conflict("The pending confirmation request is missing.")
        pending = json.loads(execution["pending_input_json"])
        if pending.get("kind") == "approval":
            return _resume_approval(db, execution_id, pending, decision, response)
        task_run_id = pending.get("task_run_id")
        task = db.execute(
            """SELECT * FROM task_runs WHERE id = ? AND execution_id = ?
               AND task_type = 'workflow_task' AND status = 'waiting'""",
            (task_run_id, execution_id),
        ).fetchone()
        if task is None:
            raise Conflict("The paused Workflow Task no longer exists.")
        root = db.execute(
            """SELECT id FROM task_runs WHERE execution_id = ?
               AND external_id = '__workflow__' AND attempt = ? AND status = 'waiting'""",
            (execution_id, task["attempt"]),
        ).fetchone()
        if root is None:
            raise Conflict("The paused Workflow root Task Run no longer exists.")

        state = json.loads(task["output_json"] or "{}")
        previous_context = str(state.get("resume_context", ""))
        human_text = response or "已确认阶段结果，无补充意见。"
        resume_context = (
            f"{previous_context}\n\n人工确认决定："
            f"{'通过，继续下一阶段' if decision == 'approve' else '退回当前阶段修改'}"
            f"\n人工意见：{human_text}"
        ).strip()
        resume_state = {
            "resume_context": resume_context[-12000:],
            "resume_from_phase": pending["phase_id"],
            "resume_action": decision,
        }
        if decision == "revise":
            phase_external_id = f"phase:{task_run_id}:{pending['phase_id']}"
            db.execute(
                """UPDATE task_runs SET status = 'queued', output_json = '{}',
                   error = '', started_at = NULL, ended_at = NULL
                   WHERE execution_id = ? AND parent_id = ? AND task_type = 'skill_phase'
                   AND external_id = ?""",
                (execution_id, task_run_id, phase_external_id),
            )
        db.execute(
            """UPDATE task_runs SET status = 'queued', output_json = ?
               WHERE id = ? AND status = 'waiting'""",
            (json.dumps(resume_state, ensure_ascii=False), task_run_id),
        )
        db.execute(
            "UPDATE task_runs SET status = 'queued' WHERE id = ? AND status = 'waiting'",
            (root["id"],),
        )
        db.execute(
            """UPDATE executions SET status = 'queued', pending_input_json = '',
               error = '', event_token_hash = '' WHERE id = ? AND status = 'awaiting_input'""",
            (execution_id,),
        )
        _event(db, execution_id, "execution.resumed", {
            "task_run_id": task_run_id,
            "phase_id": pending["phase_id"],
            "decision": decision,
            "response": human_text,
        }, task_run_id)
        return True


def _finish_agent_steps(db, task_run_id, status, error):
    db.execute(
        """WITH RECURSIVE descendants(id) AS (
               SELECT id FROM task_runs WHERE parent_id = ? AND task_type = 'agent_step'
               UNION ALL
               SELECT child.id FROM task_runs child JOIN descendants ON child.parent_id = descendants.id
               WHERE child.task_type = 'agent_step'
           )
           UPDATE task_runs SET status = ?, error = ?,
           ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now')
           WHERE id IN (SELECT id FROM descendants) AND status = 'running'""",
        (task_run_id, status, error),
    )


def complete_task_run(execution_id, task_run_id, output_text):
    with connection(write=True) as db:
        execution = db.execute(
            "SELECT status FROM executions WHERE id = ?", (execution_id,)
        ).fetchone()
        if execution is None or execution["status"] != "running":
            raise Conflict("Execution is no longer running.")
        task = db.execute(
            """SELECT status FROM task_runs
               WHERE id = ? AND execution_id = ? AND task_type = 'workflow_task'""",
            (task_run_id, execution_id),
        ).fetchone()
        if task is None or task["status"] != "running":
            raise Conflict("Only a running Workflow Task can be completed.")
        pending = db.execute(
            "SELECT pending_input_json FROM executions WHERE id = ?",
            (execution_id,),
        ).fetchone()["pending_input_json"]
        if pending:
            raise Conflict("Workflow Task cannot complete while human confirmation is pending.")
        phases = db.execute(
            """SELECT name, status, input_json FROM task_runs
               WHERE execution_id = ? AND parent_id = ? AND task_type = 'skill_phase'
               ORDER BY id""",
            (execution_id, task_run_id),
        ).fetchall()
        incomplete_gates = []
        unreported = []
        for phase in phases:
            definition = json.loads(phase["input_json"] or "{}")
            if definition.get("confirm_after") and phase["status"] != "succeeded":
                incomplete_gates.append(phase["name"])
            if definition.get("require_report") and phase["status"] != "succeeded":
                unreported.append(phase["name"])
        if incomplete_gates:
            raise Conflict(
                "Required human-confirmation phase(s) were not completed: "
                + ", ".join(incomplete_gates)
            )
        if unreported:
            raise Conflict("必需阶段未上报完成：" + "、".join(unreported))
        db.execute(
            """UPDATE task_runs SET status = 'succeeded', output_json = ?,
               ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?""",
            (json.dumps({"text": output_text}, ensure_ascii=False), task_run_id),
        )
        _finish_agent_steps(
            db, task_run_id, "cancelled", "Agent finished before reporting this step as complete."
        )
        db.execute(
            """UPDATE task_runs SET status = 'not_reported',
               error = 'The Agent completed without reporting this Skill phase.',
               ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now')
               WHERE execution_id = ? AND parent_id = ? AND task_type = 'skill_phase'
               AND status IN ('queued', 'running')""",
            (execution_id, task_run_id),
        )
        _event(db, execution_id, "task.succeeded", {
            "task_run_id": task_run_id,
        }, task_run_id)


def get_running_task_run(execution_id, task_run_id):
    with connection() as db:
        return db.execute(
            """SELECT * FROM task_runs WHERE id = ? AND execution_id = ?
               AND task_type = 'workflow_task' AND status = 'running'""",
            (task_run_id, execution_id),
        ).fetchone()


def authenticate_event(execution_id, token):
    if not token:
        return False
    with connection() as db:
        row = db.execute(
            "SELECT event_token_hash, status FROM executions WHERE id = ?",
            (execution_id,),
        ).fetchone()
    return bool(
        row
        and row["status"] == "running"
        and secrets.compare_digest(row["event_token_hash"], _hash_token(token))
    )


def record_agent_event(execution_id, event, *, worker_phase=False, artifact=None):
    event_type = event.get("event")
    supported = {
        "step_started", "step_completed", "step_failed",
        "phase_started", "phase_completed", "log", "message",
    }
    if event_type not in supported:
        raise ValueError("Unsupported Agent event.")
    with connection(write=True) as db:
        execution = db.execute(
            "SELECT status, pending_input_json FROM executions WHERE id = ?",
            (execution_id,),
        ).fetchone()
        if execution is None or execution["status"] != "running":
            raise Conflict("Execution is no longer running.")
        if execution["pending_input_json"]:
            raise Conflict("Execution has reached a human confirmation gate.")

        requested_task_id = event.get("task_run_id")
        if requested_task_id is None:
            raise ValueError("task_run_id is required.")
        parent_task = db.execute(
            """SELECT id FROM task_runs WHERE id = ? AND execution_id = ?
               AND task_type = 'workflow_task' AND status = 'running'""",
            (requested_task_id, execution_id),
        ).fetchone()
        if parent_task is None:
            raise Conflict("The referenced Workflow Task is not running.")
        parent_task_id = parent_task["id"]
        task_run_id = parent_task_id
        external_id = (event.get("step_id") or "").strip()
        scoped_external_id = f"agent:{parent_task_id}:{external_id}"

        if event_type == "step_started":
            if not external_id or len(external_id) > 120:
                raise ValueError("step_id must contain 1 to 120 characters.")
            name = (event.get("name") or external_id).strip()[:160]
            parent_id = parent_task_id
            parent_external_id = (event.get("parent_step_id") or "").strip()
            if parent_external_id:
                parent_key = f"agent:{parent_task_id}:{parent_external_id}"
                parent = db.execute(
                    """SELECT id FROM task_runs WHERE execution_id = ? AND external_id = ?
                       AND task_type = 'agent_step' ORDER BY attempt DESC LIMIT 1""",
                    (execution_id, parent_key),
                ).fetchone()
                if parent is None:
                    raise Conflict(f"Parent step '{parent_external_id}' does not exist.")
                parent_id = parent["id"]
            attempt = db.execute(
                """SELECT COALESCE(MAX(attempt), 0) + 1 AS next_attempt FROM task_runs
                   WHERE execution_id = ? AND external_id = ?""",
                (execution_id, scoped_external_id),
            ).fetchone()["next_attempt"]
            task_run_id = db.execute(
                """INSERT INTO task_runs
                   (execution_id, external_id, name, parent_id, task_type, attempt,
                    status, input_json, started_at)
                   VALUES (?, ?, ?, ?, 'agent_step', ?, 'running', ?, STRFTIME('%Y-%m-%d %H:%M:%f', 'now'))""",
                (
                    execution_id, scoped_external_id, name, parent_id, attempt,
                    json.dumps(event.get("input", {}), ensure_ascii=False),
                ),
            ).lastrowid

        elif event_type in {"step_completed", "step_failed"}:
            if not external_id:
                raise ValueError("step_id is required.")
            task = db.execute(
                """SELECT * FROM task_runs WHERE execution_id = ? AND external_id = ?
                   AND task_type = 'agent_step' AND status = 'running'
                   ORDER BY attempt DESC LIMIT 1""",
                (execution_id, scoped_external_id),
            ).fetchone()
            if task is None:
                raise Conflict(f"Running step '{external_id}' was not found.")
            task_run_id = task["id"]
            if event_type == "step_completed":
                db.execute(
                    """UPDATE task_runs SET status = 'succeeded', output_json = ?,
                       ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?""",
                    (json.dumps(event.get("output", {}), ensure_ascii=False), task_run_id),
                )
            else:
                error = (event.get("error") or "Agent reported step failure.")[:4000]
                db.execute(
                    """UPDATE task_runs SET status = 'failed', error = ?,
                       ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?""",
                    (error, task_run_id),
                )

        elif event_type in {"phase_started", "phase_completed"}:
            phase_id = (event.get("phase_id") or "").strip()
            if not phase_id or len(phase_id) > 80:
                raise ValueError("phase_id must contain 1 to 80 characters.")
            phase_external_id = f"phase:{parent_task_id}:{phase_id}"
            phase = db.execute(
                """SELECT * FROM task_runs WHERE execution_id = ? AND parent_id = ?
                   AND external_id = ? AND task_type = 'skill_phase'""",
                (execution_id, parent_task_id, phase_external_id),
            ).fetchone()
            if phase is None:
                raise Conflict(f"Declared Skill phase '{phase_id}' was not found.")
            if phase["status"] not in {"queued", "running"}:
                raise Conflict(f"Skill phase '{phase_id}' is not available.")
            phase_definition = json.loads(phase["input_json"] or "{}")
            output_file = phase_definition.get("output_file")
            if output_file and not worker_phase:
                raise Conflict("This Skill phase is completed by the Worker after saving its output.")
            ordered_phases = db.execute(
                """SELECT id, name, status FROM task_runs
                   WHERE execution_id = ? AND parent_id = ? AND task_type = 'skill_phase'
                   ORDER BY id""",
                (execution_id, parent_task_id),
            ).fetchall()
            phase_position = next(
                (index for index, item in enumerate(ordered_phases) if item["id"] == phase["id"]),
                None,
            )
            if phase_position is None:
                raise Conflict(f"Skill phase '{phase_id}' is not part of the current Task.")
            incomplete_predecessors = [
                item["name"] for item in ordered_phases[:phase_position]
                if item["status"] != "succeeded"
            ]
            if incomplete_predecessors:
                raise Conflict(
                    "Skill phases must complete in declared order; finish first: "
                    + ", ".join(incomplete_predecessors)
                )
            if event_type == "phase_started":
                db.execute(
                    """UPDATE task_runs SET status = 'running',
                       started_at = COALESCE(started_at, STRFTIME('%Y-%m-%d %H:%M:%f', 'now'))
                       WHERE id = ?""",
                    (phase["id"],),
                )
            else:
                if output_file:
                    if artifact is None or artifact[0] != output_file:
                        raise Conflict("The declared phase output file must be saved before completion.")
                    artifact_id = _insert_artifact(db, execution_id, parent_task_id, *artifact)
                else:
                    artifact_id = None
                output = event.get("output", {})
                if artifact_id is not None:
                    output = {**output, "artifact_id": artifact_id}
                db.execute(
                    """UPDATE task_runs SET status = 'succeeded', output_json = ?,
                       ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?""",
                    (json.dumps(output, ensure_ascii=False), phase["id"]),
                )
                if phase_definition.get("confirm_after"):
                    pending = {
                        "task_run_id": parent_task_id,
                        "phase_id": phase_id,
                        "phase_name": phase["name"],
                        "message": (
                            event.get("message")
                            or phase_definition.get("confirmation_message")
                            or f"请确认“{phase['name']}”阶段结果，是否继续？"
                        ),
                        "output": output,
                    }
                    db.execute(
                        "UPDATE executions SET pending_input_json = ? WHERE id = ?",
                        (json.dumps(pending, ensure_ascii=False), execution_id),
                    )
            task_run_id = phase["id"]

        elif event_type == "log":
            if external_id:
                task = db.execute(
                    """SELECT id FROM task_runs WHERE execution_id = ? AND external_id = ?
                       AND task_type = 'agent_step' ORDER BY attempt DESC LIMIT 1""",
                    (execution_id, scoped_external_id),
                ).fetchone()
                task_run_id = task["id"] if task else parent_task_id

        payload = dict(event)
        _event(db, execution_id, event_type, payload, task_run_id)
        return task_run_id




def append_output(execution_id, task_run_id, line):
    line = line[:20000]
    with connection(write=True) as db:
        execution = db.execute(
            "SELECT status FROM executions WHERE id = ?", (execution_id,)
        ).fetchone()
        if execution is None or execution["status"] != "running":
            return False
        _event(db, execution_id, "agent.stream", {"line": line}, task_run_id)
        return True


def add_artifact(execution_id, task_run_id, name, path, media_type, size):
    with connection(write=True) as db:
        row = db.execute(
            "SELECT status FROM executions WHERE id = ?", (execution_id,)
        ).fetchone()
        if row is None:
            raise Conflict("Execution does not exist.")
        if row["status"] != "running":
            raise Conflict("Artifacts can only be added while an Execution is running.")
        task = db.execute(
            """SELECT task_type, status FROM task_runs
               WHERE id = ? AND execution_id = ?""",
            (task_run_id, execution_id),
        ).fetchone()
        if (
            task is None
            or task["status"] != "running"
            or task["task_type"] not in {"workflow", "workflow_task"}
        ):
            raise Conflict("Artifacts must belong to a running Workflow or Workflow Task.")
        return _insert_artifact(db, execution_id, task_run_id, name, path, media_type, size)


def _insert_artifact(db, execution_id, task_run_id, name, path, media_type, size):
    artifact_id = db.execute(
        """INSERT INTO artifacts
           (execution_id, task_run_id, name, path, media_type, size)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (execution_id, task_run_id, name, str(path), media_type, size),
    ).lastrowid
    _event(db, execution_id, "artifact.created", {
        "artifact_id": artifact_id, "name": name, "size": size,
    }, task_run_id)
    return artifact_id


def complete_execution(execution_id, root_task_run_id, output_text):
    with connection(write=True) as db:
        execution = db.execute(
            "SELECT status FROM executions WHERE id = ?", (execution_id,)
        ).fetchone()
        if execution is None:
            raise Conflict("Execution does not exist.")
        if execution["status"] != "running":
            return False
        unfinished = db.execute(
            """SELECT COUNT(*) AS count FROM task_runs
               WHERE execution_id = ? AND task_type = 'workflow_task'
               AND status != 'succeeded'
               AND attempt = (SELECT attempt FROM task_runs WHERE id = ?)""",
            (execution_id, root_task_run_id),
        ).fetchone()["count"]
        if unfinished:
            raise Conflict("Workflow cannot complete while Task Runs are unfinished.")
        root_updated = db.execute(
            """UPDATE task_runs SET status = 'succeeded', output_json = ?,
               ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ? AND status = 'running'""",
            (json.dumps({"text": output_text}, ensure_ascii=False), root_task_run_id),
        )
        if not root_updated.rowcount:
            return False
        updated = db.execute(
            """UPDATE executions SET status = 'succeeded', output_text = ?,
               pending_input_json = '', event_token_hash = '', ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now')
               WHERE id = ? AND status = 'running'""",
            (output_text, execution_id),
        )
        if not updated.rowcount:
            return False
        _event(db, execution_id, "execution.succeeded", {"task_run_id": root_task_run_id})
        return True


def request_cancel_execution(execution_id):
    """Request cancellation; a running Worker must stop its Agent process."""
    with connection(write=True) as db:
        execution = db.execute(
            "SELECT status FROM executions WHERE id = ?", (execution_id,)
        ).fetchone()
        if execution is None:
            raise Conflict("Execution does not exist.")
        status = execution["status"]
        if status == "cancelled":
            return status
        if status == "cancelling":
            return status
        if status not in {"queued", "running", "awaiting_input"}:
            raise Conflict("Only queued, running or awaiting-input Executions can be cancelled.")

        if status in {"queued", "awaiting_input"}:
            root = db.execute(
                """SELECT id, attempt FROM task_runs WHERE execution_id = ?
                   AND external_id = '__workflow__' AND status IN ('queued', 'waiting')
                   ORDER BY attempt DESC LIMIT 1""",
                (execution_id,),
            ).fetchone()
            if root is None:
                raise Conflict("Queued or waiting Workflow root Task Run does not exist.")
            db.execute(
                """UPDATE task_runs SET status = 'cancelled',
                   error = 'Execution was cancelled by user.',
                   ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE execution_id = ?
                   AND attempt = ? AND status IN ('queued', 'blocked', 'waiting', 'running')""",
                (execution_id, root["attempt"]),
            )
            db.execute(
                """UPDATE executions SET status = 'cancelled', pending_input_json = '',
                   event_token_hash = '', error = 'Cancelled by user.',
                   ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ? AND status IN ('queued', 'awaiting_input')""",
                (execution_id,),
            )
            _event(db, execution_id, "execution.cancelled", {
                "reason": "cancelled_before_start_or_confirmation",
            })
            return "cancelled"

        db.execute(
            """UPDATE executions SET status = 'cancelling'
               WHERE id = ? AND status = 'running'""",
            (execution_id,),
        )
        _event(db, execution_id, "execution.cancellation_requested", {
            "message": "Cancellation requested by user.",
        })
        return "cancelling"




def is_execution_cancelling(execution_id):
    with connection() as db:
        row = db.execute(
            "SELECT status FROM executions WHERE id = ?", (execution_id,)
        ).fetchone()
    return bool(row and row["status"] in {"cancelling", "cancelled"})


def finish_cancel_execution(execution_id, root_task_run_id):
    """Finalize a cancellation after the Worker has stopped the active Agent process."""
    with connection(write=True) as db:
        execution = db.execute(
            "SELECT status FROM executions WHERE id = ?", (execution_id,)
        ).fetchone()
        if execution is None:
            raise Conflict("Execution does not exist.")
        if execution["status"] == "cancelled":
            return False
        if execution["status"] != "cancelling":
            return False

        root = db.execute(
            "SELECT attempt FROM task_runs WHERE id = ? AND execution_id = ?",
            (root_task_run_id, execution_id),
        ).fetchone()
        if root is None:
            raise Conflict("Workflow root Task Run does not exist.")

        db.execute(
            """UPDATE task_runs SET status = 'cancelled',
               error = 'Execution was cancelled by user.',
               ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE execution_id = ?
               AND attempt = ? AND task_type IN ('workflow_task', 'skill_phase')
               AND status IN ('queued', 'blocked', 'running', 'waiting')""",
            (execution_id, root["attempt"]),
        )
        db.execute(
            """UPDATE task_runs SET status = 'cancelled',
               error = 'Execution was cancelled by user.',
               ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE execution_id = ?
               AND task_type = 'agent_step' AND status = 'running'""",
            (execution_id,),
        )
        db.execute(
            """UPDATE task_runs SET status = 'cancelled',
               error = 'Execution was cancelled by user.',
               ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ? AND status IN ('queued', 'running', 'waiting')""",
            (root_task_run_id,),
        )
        db.execute(
            """UPDATE executions SET status = 'cancelled', error = 'Cancelled by user.',
               pending_input_json = '', event_token_hash = '', ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now')
               WHERE id = ? AND status = 'cancelling'""",
            (execution_id,),
        )
        _event(db, execution_id, "execution.cancelled", {
            "reason": "cancelled_by_user",
        }, root_task_run_id)
        return True




def fail_task_run(execution_id, task_run_id, error):
    error = str(error)[:4000]
    with connection(write=True) as db:
        execution = db.execute(
            "SELECT status FROM executions WHERE id = ?", (execution_id,)
        ).fetchone()
        if execution is None or execution["status"] != "running":
            raise Conflict("Execution is no longer running.")
        task = db.execute(
            """SELECT attempt FROM task_runs WHERE id = ? AND execution_id = ?
               AND task_type = 'workflow_task' AND status = 'running'""",
            (task_run_id, execution_id),
        ).fetchone()
        if task is None:
            raise Conflict("Only a running Workflow Task can fail.")
        db.execute(
            """UPDATE task_runs SET status = 'failed', error = ?,
               ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?""",
            (error, task_run_id),
        )
        _finish_agent_steps(db, task_run_id, "failed", error)
        db.execute(
            """UPDATE task_runs SET status = 'failed', error = ?,
               ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now')
               WHERE execution_id = ? AND parent_id = ? AND task_type = 'skill_phase'
               AND status = 'running'""",
            (error, execution_id, task_run_id),
        )
        db.execute(
            """UPDATE task_runs SET status = 'not_reported',
               error = 'The Agent failed before reporting this Skill phase.',
               ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now')
               WHERE execution_id = ? AND parent_id = ? AND task_type = 'skill_phase'
               AND status = 'queued'""",
            (execution_id, task_run_id),
        )
        db.execute(
            """UPDATE task_runs SET status = 'cancelled',
               error = 'A previous Workflow Task failed.',
               ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now')
               WHERE execution_id = ? AND attempt = ? AND task_type = 'workflow_task'
               AND status IN ('queued', 'blocked')""",
            (execution_id, task["attempt"]),
        )
        root = db.execute(
            """SELECT id FROM task_runs WHERE execution_id = ?
               AND external_id = '__workflow__' AND attempt = ? AND status = 'running'""",
            (execution_id, task["attempt"]),
        ).fetchone()
        if root:
            db.execute(
                """UPDATE task_runs SET status = 'failed', error = ?,
                   ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?""",
                (error, root["id"]),
            )
        db.execute(
            """UPDATE executions SET status = 'failed', error = ?,
               event_token_hash = '', ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?""",
            (error, execution_id),
        )
        _event(db, execution_id, "execution.failed", {"error": error}, task_run_id)


def fail_execution(execution_id, root_task_run_id, error):
    error = str(error)[:4000]
    with connection(write=True) as db:
        execution = db.execute(
            "SELECT status FROM executions WHERE id = ?", (execution_id,)
        ).fetchone()
        if execution is None:
            raise Conflict("Execution does not exist.")
        if execution["status"] != "running":
            return False
        root = db.execute(
            "SELECT attempt FROM task_runs WHERE id = ? AND execution_id = ?",
            (root_task_run_id, execution_id),
        ).fetchone()
        if root is None:
            raise Conflict("Workflow root Task Run does not exist.")
        db.execute(
            """UPDATE task_runs SET status = 'failed', error = ?,
               ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?""",
            (error, root_task_run_id),
        )
        db.execute(
            """UPDATE task_runs SET status = 'cancelled',
               error = 'Workflow ended before this Task completed.',
               ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now')
               WHERE execution_id = ? AND attempt = ? AND id != ?
               AND status IN ('queued', 'blocked', 'running')""",
            (execution_id, root["attempt"], root_task_run_id),
        )
        db.execute(
            """UPDATE executions SET status = 'failed', error = ?,
               event_token_hash = '', ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?""",
            (error, execution_id),
        )
        _event(db, execution_id, "execution.failed", {"error": error}, root_task_run_id)
        return True


def recover_worker():
    with connection(write=True) as db:
        interrupted = db.execute(
            "SELECT id, status, pending_input_json FROM executions WHERE status IN ('running', 'cancelling')"
        ).fetchall()
        for execution in interrupted:
            roots = db.execute(
                """SELECT id, attempt FROM task_runs WHERE execution_id = ?
                   AND external_id = '__workflow__' AND status = 'running'""",
                (execution["id"],),
            ).fetchall()
            if execution["status"] == "cancelling":
                db.execute(
                    """UPDATE task_runs SET status = 'cancelled',
                       error = 'Execution was cancelled while the Worker was stopping.',
                       ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE execution_id = ?
                       AND status IN ('queued', 'blocked', 'running')""",
                    (execution["id"],),
                )
                db.execute(
                    """UPDATE executions SET status = 'cancelled', error = 'Cancelled by user.',
                       event_token_hash = '', ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?""",
                    (execution["id"],),
                )
                _event(db, execution["id"], "execution.cancelled", {
                    "reason": "worker_recovered_cancellation",
                })
                continue

            if execution["pending_input_json"]:
                try:
                    pending = json.loads(execution["pending_input_json"])
                except (TypeError, ValueError):
                    pending = None
                if pending:
                    task = db.execute(
                        """SELECT parent_id, status FROM task_runs WHERE id = ?
                           AND execution_id = ? AND task_type = 'workflow_task'""",
                        (pending.get("task_run_id"), execution["id"]),
                    ).fetchone()
                    root = next(
                        (item for item in roots if task and item["id"] == task["parent_id"]),
                        None,
                    )
                    if task and task["status"] == "running" and root:
                        resume_state = {
                            "resume_context": json.dumps(
                                pending.get("output", {}), ensure_ascii=False
                            )[:12000],
                            "resume_from_phase": pending.get("phase_id", ""),
                            "resume_action": "approve",
                        }
                        db.execute(
                            """UPDATE task_runs SET status = 'waiting', output_json = ?
                               WHERE id = ? AND status = 'running'""",
                            (json.dumps(resume_state, ensure_ascii=False), pending["task_run_id"]),
                        )
                        db.execute(
                            "UPDATE task_runs SET status = 'waiting' WHERE id = ? AND status = 'running'",
                            (root["id"],),
                        )
                        db.execute(
                            """UPDATE executions SET status = 'awaiting_input',
                               event_token_hash = '' WHERE id = ? AND status = 'running'""",
                            (execution["id"],),
                        )
                        _event(db, execution["id"], "execution.awaiting_input", {
                            "task_run_id": pending["task_run_id"],
                            "phase_id": pending.get("phase_id", ""),
                            "phase_name": pending.get("phase_name", ""),
                            "message": pending.get("message", "请确认阶段结果。"),
                            "recovered": True,
                        }, pending["task_run_id"])
                        continue

            for root in roots:
                db.execute(
                    """UPDATE task_runs SET status = 'failed',
                       error = 'Worker stopped during this attempt. Retry the execution.',
                       ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?""",
                    (root["id"],),
                )
                db.execute(
                    """UPDATE task_runs SET status = 'failed',
                       error = 'Worker stopped during this Task Run.',
                       ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE execution_id = ?
                       AND attempt = ? AND task_type = 'workflow_task' AND status = 'running'""",
                    (execution["id"], root["attempt"]),
                )
                db.execute(
                    """UPDATE task_runs SET status = 'cancelled',
                       error = 'Worker stopped before this Task Run started.',
                       ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE execution_id = ?
                       AND attempt = ? AND task_type = 'workflow_task'
                       AND status IN ('queued', 'blocked')""",
                    (execution["id"], root["attempt"]),
                )
                db.execute(
                    """UPDATE task_runs SET status = 'failed',
                       error = 'Worker stopped during this Agent step.',
                       ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE execution_id = ?
                       AND task_type = 'agent_step' AND status = 'running'""",
                    (execution["id"],),
                )
                db.execute(
                    """UPDATE task_runs
                       SET status = CASE status WHEN 'running' THEN 'failed' ELSE 'not_reported' END,
                           error = 'Worker stopped before this Skill phase completed.',
                           ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now')
                       WHERE execution_id = ? AND attempt = ? AND task_type = 'skill_phase'
                       AND status IN ('running', 'queued')""",
                    (execution["id"], root["attempt"]),
                )
            db.execute(
                """UPDATE executions SET status = 'failed',
                   error = 'Worker stopped during this execution.',
                   event_token_hash = '', ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?""",
                (execution["id"],),
            )
            _event(db, execution["id"], "execution.failed", {
                "error": "Worker stopped during this execution.",
            })


def retry_task_run(execution_id, task_run_id):
    """Create a new Workflow attempt that reuses successful Tasks and retries the rest."""
    with connection(write=True) as db:
        execution = db.execute(
            "SELECT status FROM executions WHERE id = ?", (execution_id,)
        ).fetchone()
        if execution is None or execution["status"] != "failed":
            raise Conflict("Only failed Executions can retry an individual Task.")

        latest_root = db.execute(
            """SELECT * FROM task_runs WHERE execution_id = ?
               AND external_id = '__workflow__' ORDER BY attempt DESC LIMIT 1""",
            (execution_id,),
        ).fetchone()
        if latest_root is None or latest_root["status"] != "failed":
            raise Conflict("The latest Workflow attempt is not failed.")

        previous_tasks = db.execute(
            """SELECT * FROM task_runs WHERE execution_id = ?
               AND task_type = 'workflow_task' AND attempt = ? ORDER BY id""",
            (execution_id, latest_root["attempt"]),
        ).fetchall()
        if not previous_tasks:
            raise Conflict("Workflow Task Runs do not exist.")

        target = next(
            (row for row in previous_tasks if row["id"] == task_run_id),
            None,
        )
        if target is None or target["status"] != "failed":
            raise Conflict("Only a failed Task in the latest Workflow attempt can be retried.")

        definitions = {
            row["external_id"].removeprefix("workflow:"): json.loads(row["input_json"])
            for row in previous_tasks
        }
        by_task_id = {
            row["external_id"].removeprefix("workflow:"): row
            for row in previous_tasks
        }
        target_task_id = target["external_id"].removeprefix("workflow:")

        # A failed Task and all of its downstream dependents must run again.
        rerun_task_ids = {target_task_id}
        # Fail-fast also cancelled independent Tasks that had not started yet.
        rerun_task_ids.update(
            task_id for task_id, row in by_task_id.items()
            if row["status"] == "cancelled"
        )
        changed = True
        while changed:
            changed = False
            for task_id, definition in definitions.items():
                if task_id not in rerun_task_ids and any(
                    dependency in rerun_task_ids
                    for dependency in definition["depends_on"]
                ):
                    rerun_task_ids.add(task_id)
                    changed = True

        for task_id, row in by_task_id.items():
            if task_id not in rerun_task_ids and row["status"] != "succeeded":
                raise Conflict(
                    f"Task '{task_id}' is neither reusable nor part of the retry set."
                )

        attempt = latest_root["attempt"] + 1
        root_id = db.execute(
            """INSERT INTO task_runs
               (execution_id, external_id, name, task_type, attempt, status)
               VALUES (?, '__workflow__', 'Workflow', 'workflow', ?, 'queued')""",
            (execution_id, attempt),
        ).lastrowid

        rerun_ids_in_order = []
        reused_ids_in_order = []
        for previous in previous_tasks:
            task_id = previous["external_id"].removeprefix("workflow:")
            definition = definitions[task_id]
            if task_id in rerun_task_ids:
                dependencies_ready = all(
                    dependency not in rerun_task_ids
                    and by_task_id[dependency]["status"] == "succeeded"
                    for dependency in definition["depends_on"]
                )
                status = "queued" if dependencies_ready else "blocked"
                output_json = "{}"
                error = ""
                started_at = None
                ended_at = None
                reused_from = None
                rerun_ids_in_order.append(task_id)
            else:
                status = "succeeded"
                output_json = previous["output_json"]
                error = ""
                started_at = previous["started_at"]
                ended_at = previous["ended_at"]
                reused_from = previous["id"]
                reused_ids_in_order.append(task_id)

            db.execute(
                """INSERT INTO task_runs
                   (execution_id, external_id, name, parent_id, task_type, attempt,
                    status, input_json, output_json, error, started_at, ended_at,
                    reused_from_task_run_id)
                   VALUES (?, ?, ?, ?, 'workflow_task', ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    execution_id,
                    previous["external_id"],
                    previous["name"],
                    root_id,
                    attempt,
                    status,
                    previous["input_json"],
                    output_json,
                    error,
                    started_at,
                    ended_at,
                    reused_from,
                ),
            )

        db.execute(
            """UPDATE executions SET status = 'queued', error = '', output_text = '', pending_input_json = '',
               ended_at = NULL, event_token_hash = '' WHERE id = ?""",
            (execution_id,),
        )
        _event(db, execution_id, "execution.task_retry_requested", {
            "source_attempt": latest_root["attempt"],
            "attempt": attempt,
            "task_id": target_task_id,
            "rerun_task_ids": rerun_ids_in_order,
            "reused_task_ids": reused_ids_in_order,
        }, root_id)
        return attempt


def retry_execution(execution_id):
    with connection(write=True) as db:
        execution = db.execute(
            "SELECT * FROM executions WHERE id = ?", (execution_id,)
        ).fetchone()
        if execution is None or execution["status"] != "failed":
            raise Conflict("Only failed executions can be retried.")
        latest_root = db.execute(
            """SELECT * FROM task_runs WHERE execution_id = ?
               AND external_id = '__workflow__' ORDER BY attempt DESC LIMIT 1""",
            (execution_id,),
        ).fetchone()
        if latest_root is None:
            raise Conflict("Workflow root Task Run does not exist.")
        attempt = latest_root["attempt"] + 1
        root_id = db.execute(
            """INSERT INTO task_runs
               (execution_id, external_id, name, task_type, attempt, status)
               VALUES (?, '__workflow__', 'Workflow', 'workflow', ?, 'queued')""",
            (execution_id, attempt),
        ).lastrowid
        previous_tasks = db.execute(
            """SELECT * FROM task_runs WHERE execution_id = ?
               AND task_type = 'workflow_task' AND attempt = ? ORDER BY id""",
            (execution_id, latest_root["attempt"]),
        ).fetchall()
        for previous in previous_tasks:
            definition = json.loads(previous["input_json"])
            db.execute(
                """INSERT INTO task_runs
                   (execution_id, external_id, name, parent_id, task_type, attempt,
                    status, input_json)
                   VALUES (?, ?, ?, ?, 'workflow_task', ?, ?, ?)""",
                (
                    execution_id,
                    previous["external_id"],
                    previous["name"],
                    root_id,
                    attempt,
                    "queued" if not definition["depends_on"] else "blocked",
                    previous["input_json"],
                ),
            )
        db.execute(
            """UPDATE executions SET status = 'queued', error = '', output_text = '',
               pending_input_json = '', ended_at = NULL, event_token_hash = '' WHERE id = ?""",
            (execution_id,),
        )
        _event(db, execution_id, "execution.retried", {"attempt": attempt})


def list_executions(query="", status=""):
    with connection() as db:
        return db.execute(
            """SELECT e.*, w.name AS workflow_name FROM executions e
               JOIN workflows w ON w.id = e.workflow_id
               WHERE (? = '' OR e.status = ?)
                 AND (? = '' OR instr(lower(e.skill_name), lower(?))
                      OR instr(lower(e.prompt), lower(?)) OR CAST(e.id AS TEXT) = ?)
               ORDER BY e.id DESC LIMIT 200""",
            (status, status, query, query, query, query.removeprefix("#")),
        ).fetchall()


def list_workflows():
    with connection() as db:
        rows = db.execute(
            """SELECT w.*, COUNT(e.id) AS execution_count,
               MAX(e.created_at) AS last_execution_at
               FROM workflows w LEFT JOIN executions e ON e.workflow_id = w.id
               GROUP BY w.id ORDER BY last_execution_at DESC, w.name"""
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        try:
            definition = json.loads(item["definition_json"])
            item["task_count"] = len(definition.get("tasks", [])) or 1
        except (TypeError, ValueError):
            item["task_count"] = 1
        result.append(item)
    return result


def get_execution(execution_id):
    with connection() as db:
        return db.execute(
            """SELECT e.*, w.name AS workflow_name FROM executions e
               JOIN workflows w ON w.id = e.workflow_id WHERE e.id = ?""",
            (execution_id,),
        ).fetchone()


def check_execution_deletable(execution):
    if execution is None:
        raise LookupError("找不到这次执行。")
    if execution["status"] not in DELETABLE_EXECUTION_STATES:
        raise Conflict("只能删除已结束的执行记录。")


def delete_execution(execution_id):
    with connection(write=True) as db:
        execution = db.execute(
            "SELECT status, workspace, managed_workspace FROM executions WHERE id = ?", (execution_id,)
        ).fetchone()
        check_execution_deletable(execution)
        workspace_path = execution["workspace"] if execution["managed_workspace"] else ""
        db.execute(
            "INSERT INTO deleted_executions (id, workspace_path) VALUES (?, ?)",
            (execution_id, workspace_path),
        )
        db.execute("DELETE FROM artifacts WHERE execution_id = ?", (execution_id,))
        db.execute("DELETE FROM execution_events WHERE execution_id = ?", (execution_id,))
        db.execute("DELETE FROM task_runs WHERE execution_id = ?", (execution_id,))
        db.execute("DELETE FROM executions WHERE id = ?", (execution_id,))
    _purge_execution_files(execution_id, workspace_path)


def _purge_execution_files(execution_id, workspace_path=""):
    try:
        artifact_dir = DATA / "artifacts" / str(execution_id)
        _remove_execution_directory(artifact_dir, DATA.resolve() / "artifacts")
        if workspace_path:
            workspace = Path(workspace_path)
            if not workspace.name.startswith("run-"):
                raise OSError("Unexpected managed workspace name.")
            _remove_execution_directory(workspace, DATA.resolve() / "workspaces")
    except (OSError, RuntimeError):
        logging.getLogger(__name__).warning(
            "Could not remove files for deleted Execution #%s; will retry at startup.",
            execution_id, exc_info=True,
        )
        return
    with connection(write=True) as db:
        db.execute(
            "UPDATE deleted_executions SET cleanup_pending = 0 WHERE id = ?", (execution_id,)
        )


def _remove_execution_directory(directory, parent):
    if directory.parent.resolve() != parent or directory.resolve() != parent / directory.name:
        raise OSError("Execution directory resolves outside its expected location.")
    if directory.exists():
        shutil.rmtree(directory)


def get_phase_confirmations(execution_id):
    with connection() as db:
        rows = db.execute(
            """SELECT task_run_id, event_type, payload_json FROM execution_events
               WHERE execution_id = ? AND event_type IN ('execution.awaiting_input', 'execution.resumed')
               ORDER BY id""",
            (execution_id,),
        ).fetchall()
    states = {}
    for row in rows:
        payload = json.loads(row["payload_json"])
        if payload.get("phase_id"):
            key = f"phase:{row['task_run_id']}:{payload['phase_id']}"
            states[key] = payload.get("decision", "pending")
    return states


def get_task_runs(execution_id):
    with connection() as db:
        return db.execute(
            "SELECT * FROM task_runs WHERE execution_id = ? ORDER BY id",
            (execution_id,),
        ).fetchall()


def get_events(execution_id, after=0, limit=500):
    with connection() as db:
        return db.execute(
            """SELECT * FROM execution_events WHERE execution_id = ? AND id > ?
               ORDER BY id LIMIT ?""",
            (execution_id, after, limit),
        ).fetchall()


def get_artifacts(execution_id):
    with connection() as db:
        return db.execute(
            """SELECT a.*, t.attempt AS attempt, t.task_type AS task_type,
                      t.name AS task_run_name
               FROM artifacts a
               LEFT JOIN task_runs t ON t.id = a.task_run_id
               WHERE a.execution_id = ? ORDER BY a.id""",
            (execution_id,),
        ).fetchall()


def get_artifact(execution_id, artifact_id):
    with connection() as db:
        return db.execute(
            "SELECT * FROM artifacts WHERE execution_id = ? AND id = ?",
            (execution_id, artifact_id),
        ).fetchone()


def snapshot(execution_id, after=0):
    execution = get_execution(execution_id)
    if execution is None:
        return None
    events = get_events(execution_id, after, EVENT_PAGE_SIZE + 1)
    has_more_events = len(events) > EVENT_PAGE_SIZE
    return {
        "execution": dict(execution),
        "task_runs": [dict(row) for row in get_task_runs(execution_id)],
        "events": [dict(row) for row in events[:EVENT_PAGE_SIZE]],
        "has_more_events": has_more_events,
        "artifacts": [dict(row) for row in get_artifacts(execution_id)],
    }
