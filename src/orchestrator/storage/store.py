import hashlib
import json
import os
import secrets
import sqlite3
from contextlib import contextmanager
from pathlib import Path


DATA = Path(os.environ.get("KESTRA_LITE_DATA", ".kestra-lite")).resolve()
DB = DATA / "workbench.sqlite3"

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
    prompt TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    event_token_hash TEXT NOT NULL,
    output_text TEXT NOT NULL DEFAULT '',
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
    UNIQUE (execution_id, external_id, attempt)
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


def _hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _event(db, execution_id, event_type, payload, task_run_id=None):
    return db.execute(
        """INSERT INTO execution_events
           (execution_id, task_run_id, event_type, payload_json)
           VALUES (?, ?, ?, ?)""",
        (execution_id, task_run_id, event_type, json.dumps(payload, ensure_ascii=False)),
    ).lastrowid


def create_execution(skill_name, prompt, workspace, agent="trae"):
    skill_name = skill_name.strip()
    definition = {"type": "agent_skill", "skill": skill_name, "agent": agent}
    with connection(write=True) as db:
        workflow = db.execute(
            "SELECT id FROM workflows WHERE skill_name = ? AND agent = ?",
            (skill_name, agent),
        ).fetchone()
        if workflow is None:
            workflow_id = db.execute(
                """INSERT INTO workflows (name, skill_name, agent, definition_json)
                   VALUES (?, ?, ?, ?)""",
                (skill_name, skill_name, agent, json.dumps(definition, ensure_ascii=False)),
            ).lastrowid
        else:
            workflow_id = workflow["id"]
            db.execute(
                "UPDATE workflows SET updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (workflow_id,),
            )
        execution_id = db.execute(
            """INSERT INTO executions
               (workflow_id, workflow_name, skill_name, agent, workspace, prompt, event_token_hash)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (workflow_id, skill_name, skill_name, agent, workspace, prompt, ""),
        ).lastrowid
        db.execute(
            """INSERT INTO task_runs
               (execution_id, external_id, name, task_type, status)
               VALUES (?, '__agent__', 'Agent session', 'agent', 'queued')""",
            (execution_id,),
        )
        _event(db, execution_id, "execution.created", {
            "skill": skill_name, "agent": agent, "workspace": workspace,
        })
        return execution_id


def claim():
    with connection(write=True) as db:
        execution = db.execute(
            "SELECT * FROM executions WHERE status = 'queued' ORDER BY id LIMIT 1"
        ).fetchone()
        if execution is None:
            return None
        task = db.execute(
            """SELECT * FROM task_runs
               WHERE execution_id = ? AND external_id = '__agent__' AND status = 'queued'
               ORDER BY attempt DESC LIMIT 1""",
            (execution["id"],),
        ).fetchone()
        if task is None:
            raise Conflict(f"Execution {execution['id']} has no queued Agent task.")
        token = secrets.token_urlsafe(32)
        db.execute(
            """UPDATE executions SET status = 'running', event_token_hash = ?,
               started_at = COALESCE(started_at, CURRENT_TIMESTAMP), error = '' WHERE id = ?""",
            (_hash_token(token), execution["id"]),
        )
        db.execute(
            """UPDATE task_runs SET status = 'running', started_at = CURRENT_TIMESTAMP
               WHERE id = ?""",
            (task["id"],),
        )
        current = db.execute(
            "SELECT * FROM executions WHERE id = ?", (execution["id"],)
        ).fetchone()
        result = dict(current)
        result["event_token"] = token
        result["root_task_run_id"] = task["id"]
        return result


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


def record_agent_event(execution_id, event):
    event_type = event.get("event")
    if event_type not in {"step_started", "step_completed", "step_failed", "log", "message"}:
        raise ValueError("Unsupported Agent event.")
    with connection(write=True) as db:
        execution = db.execute(
            "SELECT status FROM executions WHERE id = ?", (execution_id,)
        ).fetchone()
        if execution is None or execution["status"] != "running":
            raise Conflict("Execution is no longer running.")
        task_run_id = None
        external_id = (event.get("step_id") or "").strip()
        if event_type == "step_started":
            if not external_id or len(external_id) > 120:
                raise ValueError("step_id must contain 1 to 120 characters.")
            name = (event.get("name") or external_id).strip()[:160]
            parent_id = None
            parent_external_id = (event.get("parent_step_id") or "").strip()
            if parent_external_id:
                parent = db.execute(
                    """SELECT id FROM task_runs WHERE execution_id = ? AND external_id = ?
                       ORDER BY attempt DESC LIMIT 1""",
                    (execution_id, parent_external_id),
                ).fetchone()
                if parent is None:
                    raise Conflict(f"Parent step '{parent_external_id}' does not exist.")
                parent_id = parent["id"]
            attempt = db.execute(
                """SELECT COALESCE(MAX(attempt), 0) + 1 AS next_attempt FROM task_runs
                   WHERE execution_id = ? AND external_id = ?""",
                (execution_id, external_id),
            ).fetchone()["next_attempt"]
            task_run_id = db.execute(
                """INSERT INTO task_runs
                   (execution_id, external_id, name, parent_id, task_type, attempt,
                    status, input_json, started_at)
                   VALUES (?, ?, ?, ?, 'agent_step', ?, 'running', ?, CURRENT_TIMESTAMP)""",
                (
                    execution_id, external_id, name, parent_id, attempt,
                    json.dumps(event.get("input", {}), ensure_ascii=False),
                ),
            ).lastrowid
        elif event_type in {"step_completed", "step_failed"}:
            if not external_id:
                raise ValueError("step_id is required.")
            task = db.execute(
                """SELECT * FROM task_runs WHERE execution_id = ? AND external_id = ?
                   AND status = 'running' ORDER BY attempt DESC LIMIT 1""",
                (execution_id, external_id),
            ).fetchone()
            if task is None:
                raise Conflict(f"Running step '{external_id}' was not found.")
            task_run_id = task["id"]
            if event_type == "step_completed":
                db.execute(
                    """UPDATE task_runs SET status = 'succeeded', output_json = ?,
                       ended_at = CURRENT_TIMESTAMP WHERE id = ?""",
                    (json.dumps(event.get("output", {}), ensure_ascii=False), task_run_id),
                )
            else:
                error = (event.get("error") or "Agent reported step failure.")[:4000]
                db.execute(
                    """UPDATE task_runs SET status = 'failed', error = ?,
                       ended_at = CURRENT_TIMESTAMP WHERE id = ?""",
                    (error, task_run_id),
                )
        elif event_type == "log":
            if external_id:
                task = db.execute(
                    """SELECT id FROM task_runs WHERE execution_id = ? AND external_id = ?
                       ORDER BY attempt DESC LIMIT 1""",
                    (execution_id, external_id),
                ).fetchone()
                task_run_id = task["id"] if task else None
        payload = dict(event)
        _event(db, execution_id, event_type, payload, task_run_id)
        return task_run_id


def append_output(execution_id, task_run_id, line):
    line = line[:20000]
    with connection(write=True) as db:
        _event(db, execution_id, "agent.stream", {"line": line}, task_run_id)


def add_artifact(execution_id, task_run_id, name, path, media_type, size):
    with connection(write=True) as db:
        row = db.execute(
            "SELECT status FROM executions WHERE id = ?", (execution_id,)
        ).fetchone()
        if row is None:
            raise Conflict("Execution does not exist.")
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
        db.execute(
            """UPDATE task_runs SET status = 'succeeded', output_json = ?,
               ended_at = CURRENT_TIMESTAMP WHERE id = ?""",
            (json.dumps({"text": output_text}, ensure_ascii=False), root_task_run_id),
        )
        db.execute(
            """UPDATE task_runs SET status = 'cancelled',
               error = 'Agent finished before reporting this step as complete.',
               ended_at = CURRENT_TIMESTAMP
               WHERE execution_id = ? AND status = 'running' AND id != ?""",
            (execution_id, root_task_run_id),
        )
        db.execute(
            """UPDATE executions SET status = 'succeeded', output_text = ?,
               ended_at = CURRENT_TIMESTAMP WHERE id = ?""",
            (output_text, execution_id),
        )
        _event(db, execution_id, "execution.succeeded", {"task_run_id": root_task_run_id})


def fail_execution(execution_id, root_task_run_id, error):
    error = str(error)[:4000]
    with connection(write=True) as db:
        db.execute(
            """UPDATE task_runs SET status = 'failed', error = ?,
               ended_at = CURRENT_TIMESTAMP WHERE id = ?""",
            (error, root_task_run_id),
        )
        db.execute(
            """UPDATE task_runs SET status = 'cancelled',
               error = 'Agent process ended before this step completed.',
               ended_at = CURRENT_TIMESTAMP
               WHERE execution_id = ? AND status = 'running' AND id != ?""",
            (execution_id, root_task_run_id),
        )
        db.execute(
            """UPDATE executions SET status = 'failed', error = ?,
               ended_at = CURRENT_TIMESTAMP WHERE id = ?""",
            (error, execution_id),
        )
        _event(db, execution_id, "execution.failed", {"error": error}, root_task_run_id)


def recover_worker():
    with connection(write=True) as db:
        running = db.execute(
            "SELECT id FROM executions WHERE status = 'running'"
        ).fetchall()
        for execution in running:
            db.execute(
                """UPDATE task_runs SET status = 'failed',
                   error = 'Worker stopped during this attempt. Retry the execution.',
                   ended_at = CURRENT_TIMESTAMP
                   WHERE execution_id = ? AND external_id = '__agent__' AND status = 'running'""",
                (execution["id"],),
            )
            db.execute(
                """UPDATE task_runs SET status = 'cancelled',
                   error = 'Worker stopped before this step completed.',
                   ended_at = CURRENT_TIMESTAMP
                   WHERE execution_id = ? AND status = 'running'""",
                (execution["id"],),
            )
            db.execute(
                """UPDATE executions SET status = 'failed',
                   error = 'Worker stopped during this execution.',
                   ended_at = CURRENT_TIMESTAMP WHERE id = ?""",
                (execution["id"],),
            )


def retry_execution(execution_id):
    with connection(write=True) as db:
        execution = db.execute(
            "SELECT status FROM executions WHERE id = ?", (execution_id,)
        ).fetchone()
        if execution is None or execution["status"] != "failed":
            raise Conflict("Only failed executions can be retried.")
        latest = db.execute(
            """SELECT COALESCE(MAX(attempt), 0) AS attempt FROM task_runs
               WHERE execution_id = ? AND external_id = '__agent__'""",
            (execution_id,),
        ).fetchone()["attempt"]
        db.execute(
            """INSERT INTO task_runs
               (execution_id, external_id, name, task_type, attempt, status)
               VALUES (?, '__agent__', 'Agent session', 'agent', ?, 'queued')""",
            (execution_id, latest + 1),
        )
        db.execute(
            """UPDATE executions SET status = 'queued', error = '', ended_at = NULL,
               event_token_hash = '' WHERE id = ?""",
            (execution_id,),
        )
        _event(db, execution_id, "execution.retried", {"attempt": latest + 1})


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
        return db.execute(
            """SELECT w.*, COUNT(e.id) AS execution_count,
               MAX(e.created_at) AS last_execution_at
               FROM workflows w LEFT JOIN executions e ON e.workflow_id = w.id
               GROUP BY w.id ORDER BY last_execution_at DESC, w.name"""
        ).fetchall()


def get_execution(execution_id):
    with connection() as db:
        return db.execute(
            """SELECT e.*, w.name AS workflow_name FROM executions e
               JOIN workflows w ON w.id = e.workflow_id WHERE e.id = ?""",
            (execution_id,),
        ).fetchone()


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
            "SELECT * FROM artifacts WHERE execution_id = ? ORDER BY id",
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
    return {
        "execution": dict(execution),
        "task_runs": [dict(row) for row in get_task_runs(execution_id)],
        "events": [dict(row) for row in get_events(execution_id, after)],
        "artifacts": [dict(row) for row in get_artifacts(execution_id)],
    }
