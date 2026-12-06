import hashlib
import json
import logging
import re
import secrets
import shutil
import sqlite3
from contextlib import contextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath

from orchestrator.config import data_root
from orchestrator.output_files import is_windows_reserved_component, validate_patterns


DATA = data_root()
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
    deleted_at TEXT,
    UNIQUE (skill_name, agent)
);
CREATE TABLE IF NOT EXISTS executions (
    id INTEGER PRIMARY KEY,
    workflow_id INTEGER NOT NULL REFERENCES workflows(id),
    workflow_name TEXT NOT NULL,
    skill_name TEXT NOT NULL,
    agent TEXT NOT NULL,
    workspace TEXT NOT NULL,
    scratch_path TEXT NOT NULL DEFAULT '',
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
    resolved_inputs_json TEXT NOT NULL DEFAULT '[]',
    error TEXT NOT NULL DEFAULT '',
    started_at TEXT,
    ended_at TEXT,
    reused_from_task_run_id INTEGER,
    UNIQUE (execution_id, external_id, attempt)
);
CREATE TABLE IF NOT EXISTS deleted_executions (
    id INTEGER PRIMARY KEY,
    cleanup_pending INTEGER NOT NULL DEFAULT 1,
    workspace_path TEXT NOT NULL DEFAULT '',
    scratch_path TEXT NOT NULL DEFAULT ''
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
CREATE TABLE IF NOT EXISTS artifact_sources (
    task_run_id INTEGER NOT NULL REFERENCES task_runs(id),
    source_path TEXT NOT NULL,
    digest BLOB NOT NULL,
    artifact_id INTEGER NOT NULL UNIQUE REFERENCES artifacts(id) ON DELETE CASCADE,
    PRIMARY KEY (task_run_id, source_path, digest)
);
CREATE TABLE IF NOT EXISTS explicit_artifacts (
    artifact_id INTEGER PRIMARY KEY REFERENCES artifacts(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS skill_reviews (
    id TEXT PRIMARY KEY,
    skill_name TEXT NOT NULL,
    skill_path TEXT NOT NULL,
    status TEXT NOT NULL,
    result_json TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    started_at TEXT,
    ended_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_skill_reviews_created ON skill_reviews(created_at DESC);
CREATE TABLE IF NOT EXISTS skill_lab_cleanup_records (
    session_id TEXT PRIMARY KEY,
    skill_name TEXT NOT NULL,
    source_filename TEXT NOT NULL DEFAULT '',
    session_created_at TEXT NOT NULL DEFAULT '',
    session_bytes INTEGER NOT NULL DEFAULT 0,
    review_bytes INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    requested_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    completed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_skill_lab_cleanup_status_completed
    ON skill_lab_cleanup_records(status, completed_at DESC);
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
def connection(write=False, *, timeout=15):
    db = sqlite3.connect(DB, timeout=timeout)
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
    with connection(write=True) as db:
        if "deleted_at" not in {row["name"] for row in db.execute("PRAGMA table_info(workflows)")}:
            db.execute("ALTER TABLE workflows ADD COLUMN deleted_at TEXT")
    _migrate_task_run_reuse_metadata()
    _migrate_pending_input_metadata()
    _migrate_event_count()
    _migrate_execution_workspace()
    _migrate_legacy_executions()
    recover_interrupted_skill_reviews()
    with connection() as db:
        pending_cleanup = db.execute(
            "SELECT id, workspace_path, scratch_path FROM deleted_executions WHERE cleanup_pending = 1"
        ).fetchall()
    for row in pending_cleanup:
        _purge_execution_files(row["id"], row["workspace_path"], row["scratch_path"])


def _migrate_execution_workspace():
    with connection(write=True) as db:
        executions = {row["name"] for row in db.execute("PRAGMA table_info(executions)")}
        if "sandbox_mode" not in executions:
            db.execute("ALTER TABLE executions ADD COLUMN sandbox_mode TEXT NOT NULL DEFAULT 'read-only'")
        if "managed_workspace" not in executions:
            db.execute("ALTER TABLE executions ADD COLUMN managed_workspace INTEGER NOT NULL DEFAULT 0")
        if "scratch_path" not in executions:
            db.execute("ALTER TABLE executions ADD COLUMN scratch_path TEXT NOT NULL DEFAULT ''")
        deleted = {row["name"] for row in db.execute("PRAGMA table_info(deleted_executions)")}
        if "workspace_path" not in deleted:
            db.execute("ALTER TABLE deleted_executions ADD COLUMN workspace_path TEXT NOT NULL DEFAULT ''")
        if "scratch_path" not in deleted:
            db.execute("ALTER TABLE deleted_executions ADD COLUMN scratch_path TEXT NOT NULL DEFAULT ''")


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
        if "resolved_inputs_json" not in columns:
            db.execute(
                "ALTER TABLE task_runs ADD COLUMN resolved_inputs_json TEXT NOT NULL DEFAULT '[]'"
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
                    "type": "skill",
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


def _normalize_task_contract(items, task_id, kind):
    if items is None:
        return []
    if not isinstance(items, list):
        raise ValueError(f"Task '{task_id}' 的 {kind} 必须是列表。")
    result = []
    names = set()
    output_paths = set()
    allowed = {"name", "required"} if kind == "inputs" else {"name", "path"}
    for index, item in enumerate(items):
        if not isinstance(item, dict) or set(item) - allowed:
            raise ValueError(f"Task '{task_id}' 的 {kind}[{index}] 格式无效。")
        name = item.get("name")
        if not isinstance(name, str) or not TASK_ID_PATTERN.fullmatch(name.strip()):
            raise ValueError(f"Task '{task_id}' 的 {kind} 名称格式无效。")
        name = name.strip()
        if name.endswith(".") or is_windows_reserved_component(name):
            raise ValueError(
                f"Task '{task_id}' 的 {kind} 名称不能以点结尾或使用 Windows 保留设备名。"
            )
        name_key = name.casefold() if kind == "inputs" else name
        if name_key in names:
            raise ValueError(f"Task '{task_id}' 的 {kind} 存在重复名称：{name}")
        names.add(name_key)
        if kind == "inputs":
            required = item.get("required", True)
            if not isinstance(required, bool):
                raise ValueError(f"Task '{task_id}' 的 input '{name}' required 必须是布尔值。")
            result.append({"name": name, "required": required})
        else:
            path = item.get("path")
            if not isinstance(path, str) or not path.strip():
                raise ValueError(f"Task '{task_id}' 的 output '{name}' 必须声明 path。")
            path = path.strip().replace("\\", "/")
            parts = path.split("/")
            if (len(path) > 512 or path.startswith("/") or PureWindowsPath(path).drive
                    or ":" in path or "\x00" in path
                    or any(part in {"", ".", ".."} for part in parts)
                    or any(char in path for char in "*?[]")
                    or any(
                        part.endswith((" ", "."))
                        or any(ord(char) < 32 or char in '<>"|' for char in part)
                        or is_windows_reserved_component(part)
                        for part in parts
                    )
                    or parts[0].casefold() == ".kestra"):
                raise ValueError(f"Task '{task_id}' 的 output '{name}' 必须使用安全的 Workspace 相对文件路径。")
            normalized_path = PurePosixPath(*parts).as_posix()
            path_key = tuple(part.casefold() for part in PurePosixPath(normalized_path).parts)
            if any(
                path_key[:len(existing)] == existing or existing[:len(path_key)] == path_key
                for existing in output_paths
            ):
                raise ValueError(
                    f"Task '{task_id}' 的 Task outputs 路径冲突或存在父子路径重叠：{normalized_path}"
                )
            output_paths.add(path_key)
            result.append({"name": name, "path": normalized_path})
    return result



def _normalize_input_bindings(raw_bindings, task_id):
    if not isinstance(raw_bindings, list):
        raise ValueError(f"Task '{task_id}' 的 input_bindings 必须是列表。")
    result = []
    seen = set()
    for binding in raw_bindings:
        if (not isinstance(binding, dict) or set(binding) != {"input", "from_task", "output"}
                or not all(isinstance(binding.get(key), str) for key in ("input", "from_task", "output"))):
            raise ValueError(f"Task '{task_id}' 的 input binding 格式无效。")
        input_name = binding["input"].strip()
        source_id = binding["from_task"].strip()
        output_name = binding["output"].strip()
        if not all(TASK_ID_PATTERN.fullmatch(value) for value in (input_name, source_id, output_name)):
            raise ValueError(f"Task '{task_id}' 的 input binding 名称或来源格式无效。")
        key = (input_name, source_id, output_name)
        if key in seen:
            raise ValueError(f"Task '{task_id}' 的 input '{input_name}' 包含重复来源。")
        seen.add(key)
        result.append({"input": input_name, "from_task": source_id, "output": output_name})
    return result


def _task_ancestors(task_id, by_id, cache):
    if task_id in cache:
        return cache[task_id]
    result = set()
    pending = list(by_id[task_id]["depends_on"])
    while pending:
        current = pending.pop()
        if current in result:
            continue
        result.add(current)
        pending.extend(by_id[current]["depends_on"])
    cache[task_id] = result
    return result


def _input_candidates(task, input_name, by_id, ancestor_cache):
    ancestors = _task_ancestors(task["id"], by_id, ancestor_cache)
    candidates = []
    # Iterate in Workflow definition order; ancestor sets have no stable ordering.
    for producer_id in by_id:
        if producer_id not in ancestors:
            continue
        producer = by_id[producer_id]
        if producer["type"] == "skill":
            outputs = producer.get("skill_outputs", [])
        elif producer["type"] == "agent":
            outputs = producer.get("outputs", [])
        else:
            continue
        for output in outputs:
            approvals = [
                ancestor_id for ancestor_id in by_id
                if ancestor_id in ancestors
                and by_id[ancestor_id]["type"] == "approval"
                and by_id[ancestor_id]["depends_on"] == [producer_id]
            ]
            # Approval Tasks proxy outputs from their direct Skill or Agent dependency.
            for source_id in approvals or [producer_id]:
                candidate = {"input": input_name, "from_task": source_id, "output": output["name"]}
                if candidate not in candidates:
                    candidates.append(candidate)
    return candidates


def validate_workflow_tasks(tasks):
    if not isinstance(tasks, list) or not 1 <= len(tasks) <= 20:
        raise ValueError("Workflow 必须包含 1 到 20 个 Task。")

    normalized = []
    ids = set()
    for index, raw in enumerate(tasks):
        if not isinstance(raw, dict):
            raise ValueError(f"Task #{index + 1} 必须是 JSON 对象。")
        unknown_fields = set(raw) - {
            "id", "name", "skill", "agent", "prompt", "depends_on", "timeout_seconds",
            "output_files", "type", "message", "interactive", "skill_inputs",
            "skill_outputs", "input_bindings", "skills", "inputs", "outputs",
        }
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

        kind = raw.get("type", "skill")
        if kind not in ("skill", "agent", "approval"):
            raise ValueError(f"Task '{task_id}' 的 type 必须是 skill、agent 或 approval。")
        raw_name = raw.get("name") or task_id
        if kind == "approval":
            if set(raw) & {
                "skill", "agent", "prompt", "timeout_seconds", "output_files", "interactive",
                "skill_inputs", "skill_outputs", "input_bindings", "skills", "inputs", "outputs",
            }:
                raise ValueError(f"Approval '{task_id}' 不接受 Agent 执行字段。")
            dependencies = raw.get("depends_on")
            message = raw.get("message", "请确认上游任务结果，是否继续？")
            if (not isinstance(raw_name, str) or not raw_name.strip() or len(raw_name.strip()) > 120
                or not isinstance(message, str) or len(message) > 1000
                or not isinstance(dependencies, list) or len(dependencies) != 1
                or not isinstance(dependencies[0], str) or dependencies[0] == task_id):
                raise ValueError(f"Approval '{task_id}' 必须依赖一个 Skill Task 或 Agent Task，名称和确认消息须有效。")
            normalized.append({"id": task_id, "name": raw_name.strip(), "type": "approval",
                               "depends_on": dependencies, "message": message})
            continue
        if kind == "agent":
            if set(raw) & {"skill", "skill_inputs", "skill_outputs", "message"}:
                raise ValueError(f"Agent Task '{task_id}' 不接受单 Skill、Approval 消息或 Skill 声明字段。")
            raw_skills = raw.get("skills")
            raw_agent = raw.get("agent", "trae")
            raw_prompt = raw.get("prompt", "")
            if not isinstance(raw_name, str) or not isinstance(raw_agent, str) or not isinstance(raw_prompt, str):
                raise ValueError(f"Agent Task '{task_id}' 的 name、agent 和 prompt 必须是字符串。")
            name = raw_name.strip()
            agent = raw_agent.strip().lower()
            prompt = raw_prompt.strip()
            if not name or len(name) > 120:
                raise ValueError(f"Agent Task '{task_id}' 的 name 长度必须为 1 到 120。")
            if agent != "trae":
                raise ValueError(f"当前仅支持 trae Agent，Task '{task_id}' 使用了 {agent}。")
            if not isinstance(raw_skills, list) or not 1 <= len(raw_skills) <= 10:
                raise ValueError(f"Agent Task '{task_id}' 必须选择 1 到 10 个可用 Skill。")
            if any(not isinstance(item, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", item.strip())
                   for item in raw_skills):
                raise ValueError(f"Agent Task '{task_id}' 包含无效的 Skill 名称。")
            skills = [item.strip() for item in raw_skills]
            if len(skills) != len(set(skills)):
                raise ValueError(f"Agent Task '{task_id}' 不能重复选择同一个 Skill。")
            if not prompt:
                raise ValueError(f"Agent Task '{task_id}' 必须填写任务目标 Prompt。")
            if len(prompt) > 20000:
                raise ValueError(f"Agent Task '{task_id}' 的 prompt 长度不能超过 20000。")
            depends_on = raw.get("depends_on", [])
            if (
                not isinstance(depends_on, list)
                or any(not isinstance(item, str) for item in depends_on)
                or len(depends_on) != len(set(depends_on))
            ):
                raise ValueError(f"Agent Task '{task_id}' 的 depends_on 必须是无重复的字符串数组。")
            if task_id in depends_on:
                raise ValueError(f"Agent Task '{task_id}' 不能依赖自身。")
            timeout_seconds = raw.get("timeout_seconds")
            if timeout_seconds is not None and (
                isinstance(timeout_seconds, bool)
                or not isinstance(timeout_seconds, int)
                or not 1 <= timeout_seconds <= 86400
            ):
                raise ValueError(f"Agent Task '{task_id}' 的 timeout_seconds 必须是 1 到 86400 的整数。")
            output_files = validate_patterns(raw.get("output_files", []))
            inputs = _normalize_task_contract(raw.get("inputs", []), task_id, "inputs")
            outputs = _normalize_task_contract(raw.get("outputs", []), task_id, "outputs")
            input_bindings = _normalize_input_bindings(raw.get("input_bindings", []), task_id)
            normalized.append({
                "id": task_id,
                "name": name,
                "type": "agent",
                "agent": agent,
                "skills": skills,
                "prompt": prompt,
                "interactive": True,
                **({"inputs": inputs} if inputs else {}),
                **({"outputs": outputs} if outputs else {}),
                **({"input_bindings": input_bindings} if input_bindings else {}),
                **({"output_files": output_files} if output_files else {}),
                "depends_on": depends_on,
                "timeout_seconds": timeout_seconds,
            })
            continue
        if "skills" in raw:
            raise ValueError(f"Skill Task '{task_id}' 不接受 Agent Task 的 skills 字段。")
        if "inputs" in raw or "outputs" in raw:
            raise ValueError(f"Skill Task '{task_id}' 的 I/O 契约必须来自 SKILL.md，不接受 Workflow inputs/outputs。")
        if "message" in raw:
            raise ValueError(f"Task '{task_id}' 的 message 仅用于 approval。")
        raw_skill = raw.get("skill")
        raw_agent = raw.get("agent", "trae")
        raw_prompt = raw.get("prompt", "")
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
        if len(prompt) > 20000:
            raise ValueError(f"Task '{task_id}' 的 prompt 长度不能超过 20000。")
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
        # All Skill Tasks use the resumable multi-turn ACP lifecycle.
        # Ignore the legacy opt-in flag so old clients and saved definitions migrate safely.
        interactive = True
        output_files = validate_patterns(raw.get("output_files", []))
        skill_inputs = _normalize_task_contract(raw.get("skill_inputs", []), task_id, "inputs")
        skill_outputs = _normalize_task_contract(raw.get("skill_outputs", []), task_id, "outputs")
        input_bindings = _normalize_input_bindings(raw.get("input_bindings", []), task_id)
        normalized.append({
            "id": task_id,
            "name": name,
            "skill": skill,
            "agent": agent,
            "prompt": prompt,
            **({"output_files": output_files} if output_files else {}),
            "interactive": True,
            **({"skill_inputs": skill_inputs} if skill_inputs else {}),
            **({"skill_outputs": skill_outputs} if skill_outputs else {}),
            **({"input_bindings": input_bindings} if input_bindings else {}),
            "depends_on": depends_on,
            "timeout_seconds": timeout_seconds,
            "type": "skill",
        })

    by_id = {task["id"]: task for task in normalized}
    for task in normalized:
        missing = [dependency for dependency in task["depends_on"] if dependency not in by_id]
        if missing:
            raise ValueError(
                f"Task '{task['id']}' 依赖不存在的 Task：{', '.join(missing)}"
            )

    for task in normalized:
        if task.get("type") == "approval" and by_id[task["depends_on"][0]].get("type") not in {"skill", "agent"}:
            raise ValueError("Approval 必须直接依赖一个 Skill Task 或 Agent Task。")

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

    ancestor_cache = {}
    for task in normalized:
        if task["type"] == "skill":
            input_definitions = task.get("skill_inputs", [])
        elif task["type"] == "agent":
            input_definitions = task.get("inputs", [])
        else:
            continue
        if not input_definitions:
            if task.get("input_bindings"):
                raise ValueError(f"Task '{task['id']}' 没有声明输入，不能配置 input_bindings。")
            continue
        declared = {item["name"]: item for item in input_definitions}
        bindings = {}
        for item in task.get("input_bindings", []):
            bindings.setdefault(item["input"], []).append(item)
        unknown_bindings = set(bindings) - set(declared)
        if unknown_bindings:
            raise ValueError(
                f"Task '{task['id']}' 绑定了未声明的输入：{', '.join(sorted(unknown_bindings))}"
            )
        resolved = []
        for input_name, input_definition in declared.items():
            candidates = _input_candidates(task, input_name, by_id, ancestor_cache)
            selected = bindings.get(input_name, [])
            if selected:
                invalid = [item for item in selected if item not in candidates]
                if invalid:
                    raise ValueError(
                        f"Task '{task['id']}' 的输入 '{input_name}' 绑定来源无效，必须来自前置依赖中声明的输出。"
                    )
                resolved.extend(selected)
            else:
                exact_matches = [item for item in candidates if item["output"] == input_name]
                if len(exact_matches) == 1:
                    resolved.append(exact_matches[0])
                elif candidates and input_definition["required"]:
                    raise ValueError(
                        f"Task '{task['id']}' 的必需输入 '{input_name}' 存在多个候选或非同名文件，请至少选择一个来源。"
                    )
                elif not candidates and input_definition["required"]:
                    raise ValueError(
                        f"Task '{task['id']}' 的必需输入 '{input_name}' 没有匹配的前置输出。"
                    )
        if resolved:
            task["input_bindings"] = resolved
        else:
            task.pop("input_bindings", None)
    return normalized

    return normalized

def _workflow_definition(name, tasks):
    name = str(name).strip()
    if not name or len(name) > 120:
        raise ValueError("Workflow 名称长度必须为 1 到 120。")
    tasks = validate_workflow_tasks(tasks)
    definition = {
        "type": "agent_dag",
        "version": 1,
        "tasks": tasks,
    }
    return name, json.dumps(definition, ensure_ascii=False)


def create_workflow(name, tasks):
    name, definition = _workflow_definition(name, tasks)
    slug = "workflow-" + secrets.token_hex(5)
    with connection(write=True) as db:
        workflow_id = db.execute(
            """INSERT INTO workflows (name, skill_name, agent, definition_json)
               VALUES (?, ?, 'workflow', ?)""",
            (name, slug, definition),
        ).lastrowid
        return workflow_id


def update_workflow(workflow_id, name, tasks):
    name, definition = _workflow_definition(name, tasks)
    with connection(write=True) as db:
        changed = db.execute(
            """UPDATE workflows SET name = ?, definition_json = ?
               WHERE id = ? AND agent = 'workflow' AND deleted_at IS NULL""",
            (name, definition, workflow_id),
        ).rowcount
        if not changed:
            raise LookupError("Workflow 不存在或已删除。")


def _insert_execution(db, workflow, workspace, prompt, tasks, sandbox_mode="read-only", managed_workspace=False, scratch_path=""):
    workflow_id = workflow["id"]
    skill_name = workflow["name"]
    agent = workflow["agent"]
    execution_id = db.execute(
        """INSERT INTO executions
           (id, workflow_id, workflow_name, skill_name, agent, workspace, sandbox_mode,
            managed_workspace, scratch_path, prompt, event_token_hash)
           VALUES (MAX(
               COALESCE((SELECT MAX(id) FROM executions), 0),
               COALESCE((SELECT MAX(id) FROM deleted_executions), 0)
           ) + 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, '')""",
        (workflow_id, workflow["name"], skill_name, agent, workspace, sandbox_mode, managed_workspace, scratch_path, prompt),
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


def get_workflow(workflow_id):
    with connection() as db:
        return db.execute(
            "SELECT * FROM workflows WHERE id = ? AND agent = 'workflow' AND deleted_at IS NULL", (workflow_id,)
        ).fetchone()


def delete_workflow(workflow_id):
    with connection(write=True) as db:
        changed = db.execute(
            """UPDATE workflows SET deleted_at = CURRENT_TIMESTAMP
               WHERE id = ? AND agent = 'workflow' AND deleted_at IS NULL""",
            (workflow_id,),
        ).rowcount
        if not changed:
            raise LookupError("Workflow 不存在或已删除。")


def _allocate_scratch(workspace):
    """Allocate a platform-owned directory separate from the managed output root."""
    workspace = Path(workspace).resolve(strict=True)
    root = DATA.resolve() / "scratch"
    if not workspace.name.startswith("run-") or not workspace.is_dir():
        raise OSError("Invalid managed workspace")
    if root.is_symlink() or root.is_relative_to(workspace) or workspace.is_relative_to(root):
        raise OSError("Scratch and Workspace must be separate directories.")
    root.mkdir(parents=True, exist_ok=True)
    if root.resolve(strict=True) != root:
        raise OSError("Invalid scratch root")
    scratch = root / workspace.name
    scratch.mkdir(exist_ok=False)
    return scratch


def create_workflow_execution(workflow_id, workspace, *, sandbox_mode="read-only", managed_workspace=False):
    if sandbox_mode not in SANDBOX_MODES:
        raise ValueError("不支持的工作区权限。")
    if managed_workspace and sandbox_mode != "workspace-write":
        raise ValueError("新建工作区必须使用 workspace-write 模式。")
    scratch = None
    try:
        with connection(write=True) as db:
            workflow = db.execute(
                "SELECT * FROM workflows WHERE id = ? AND agent = 'workflow' AND deleted_at IS NULL",
                (workflow_id,),
            ).fetchone()
            if workflow is None:
                raise Conflict("Workflow 不存在。")
            definition = json.loads(workflow["definition_json"])
            tasks = validate_workflow_tasks(definition.get("tasks"))
            prompt = f"执行 Workflow：{workflow['name']}"
            if managed_workspace:
                scratch = _allocate_scratch(workspace)
            execution_id = _insert_execution(
                db, workflow, workspace, prompt, tasks, sandbox_mode, managed_workspace,
                str(scratch) if scratch is not None else "",
            )
        return execution_id
    except BaseException:
        if scratch is not None:
            try:
                scratch.rmdir()
            except OSError:
                logging.getLogger(__name__).warning("Could not roll back scratch allocation.", exc_info=True)
        raise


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
                """UPDATE task_runs SET status = 'running', started_at = COALESCE(started_at, STRFTIME('%Y-%m-%d %H:%M:%f', 'now'))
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


def _task_artifacts(db, execution_id, task):
    """Resolve archived files through reused Task Runs and approved upstream results."""
    visited = set()
    result = {}
    while task and task["id"] not in visited:
        visited.add(task["id"])
        output = json.loads(task["output_json"] or "{}")
        active = output.get("active_artifact_ids")
        for row in db.execute(
            "SELECT id, name, path FROM artifacts WHERE execution_id = ? AND task_run_id = ? ORDER BY id",
            (execution_id, task["id"]),
        ):
            if active is None or row["id"] in active:
                result[row["id"]] = dict(row)
        source_id = output.get("approved_task_run_id") or task["reused_from_task_run_id"]
        if not source_id:
            break
        task = db.execute("SELECT * FROM task_runs WHERE execution_id = ? AND id = ?",
                          (execution_id, source_id)).fetchone()
    return list(result.values())


def _resolve_named_output(db, execution_id, task, output_name):
    """Resolve a named output through approval and successful-run reuse links."""
    visited = set()
    while task and task["id"] not in visited:
        visited.add(task["id"])
        output = json.loads(task["output_json"] or "{}")
        named_outputs = output.get("named_outputs") or {}
        declaration = named_outputs.get(output_name)
        if isinstance(declaration, dict):
            artifact_id = declaration.get("artifact_id")
            producer_run_id = declaration.get("task_run_id") or task["id"]
            artifact = db.execute(
                """SELECT id, name, path, media_type, size FROM artifacts
                   WHERE id = ? AND execution_id = ? AND task_run_id = ?""",
                (artifact_id, execution_id, producer_run_id),
            ).fetchone() if type(artifact_id) is int and type(producer_run_id) is int else None
            if artifact is not None:
                producer = db.execute(
                    "SELECT external_id FROM task_runs WHERE id = ? AND execution_id = ?",
                    (producer_run_id, execution_id),
                ).fetchone()
                if producer is not None:
                    producer_task_id = producer["external_id"].removeprefix("workflow:")
                    return dict(artifact), declaration, producer_run_id, producer_task_id
        source_id = output.get("approved_task_run_id") or task["reused_from_task_run_id"]
        if not source_id:
            break
        task = db.execute(
            "SELECT * FROM task_runs WHERE id = ? AND execution_id = ?",
            (source_id, execution_id),
        ).fetchone()
    return None


def claim_next_task(execution_id):
    with connection(write=True) as db:
        execution = db.execute(
            "SELECT status, workspace FROM executions WHERE id = ?", (execution_id,)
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
                input_errors = []
                for binding in definition.get("input_bindings", []):
                    source = by_external_id.get("workflow:" + binding["from_task"])
                    if source and source["status"] in {"failed", "cancelled"}:
                        input_errors.append(
                            f"缺少输入 '{binding['input']}'：前置节点 '{source['name']}' "
                            f"未能提供输出 '{binding['output']}'。"
                        )
                error = "；".join(input_errors) or "A dependency did not complete successfully."
                db.execute(
                    """UPDATE task_runs SET status = 'cancelled', error = ?,
                       ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?""",
                    (error, row["id"]),
                )
                _event(db, execution_id, "task.cancelled", {
                    "task_id": definition["id"], "reason": "dependency_failed", "error": error,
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

        definition = json.loads(ready["input_json"])
        resolved_inputs = []
        for binding in definition.get("input_bindings", []):
            source = by_external_id.get("workflow:" + binding["from_task"])
            resolved = _resolve_named_output(db, execution_id, source, binding["output"]) if source else None
            if resolved is None:
                source_name = source["name"] if source else binding["from_task"]
                error = (
                    f"Task '{definition['id']}' 缺少输入 '{binding['input']}'："
                    f"前置节点 '{source_name}' 没有可用的已归档输出 '{binding['output']}'。"
                )
                db.execute(
                    """UPDATE task_runs SET status = 'failed', error = ?,
                       ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now')
                       WHERE id = ? AND status = 'queued'""",
                    (error, ready["id"]),
                )
                _event(db, execution_id, "task.failed", {
                    "task_id": definition["id"], "error": error,
                }, ready["id"])
                return None
            artifact, declaration, producer_run_id, producer_task_id = resolved
            suffix = (
                "".join(Path(artifact["name"]).suffixes)
                or "".join(Path(declaration.get("path", "")).suffixes)
            )
            bindings_for_input = [
                item for item in definition.get("input_bindings", [])
                if item["input"] == binding["input"]
            ]
            if len(bindings_for_input) > 1:
                # Distinguish multiple outputs from the same producer even when their
                # file suffixes match; keep the generated filename short on Windows.
                binding_key = f"{binding['from_task']}|{binding['output']}"
                binding_suffix = hashlib.sha256(binding_key.encode("utf-8")).hexdigest()[:12]
                materialized_name = f"{binding['input']}__{binding_suffix}"
            else:
                materialized_name = binding["input"]
            target_path = (
                Path(execution["workspace"]).resolve() / ".kestra" / "inputs"
                / f"task-run-{ready['id']}" / f"{materialized_name}{suffix}"
            )
            resolved_inputs.append({
                "name": materialized_name,
                "input": binding["input"],
                "from_task": binding["from_task"],
                "output": binding["output"],
                "source_task_id": producer_task_id,
                "source_task_run_id": producer_run_id,
                "artifact_id": artifact["id"],
                "artifact_name": artifact["name"],
                "artifact_path": artifact["path"],
                "media_type": artifact["media_type"],
                "size": artifact["size"],
                "digest": declaration.get("digest", ""),
                "target_path": str(target_path),
            })

        claimed_update = db.execute(
            """UPDATE task_runs SET status = 'running',
               started_at = COALESCE(started_at, STRFTIME('%Y-%m-%d %H:%M:%f', 'now')),
               resolved_inputs_json = ?
               WHERE id = ? AND status = 'queued'""",
            (json.dumps(resolved_inputs, ensure_ascii=False), ready["id"]),
        )
        if not claimed_update.rowcount:
            return None
        _event(db, execution_id, "task.started", {
            "task_id": ready["external_id"].removeprefix("workflow:"),
            "name": ready["name"],
        }, ready["id"])
        claimed = db.execute(
            "SELECT * FROM task_runs WHERE id = ?", (ready["id"],)
        ).fetchone()
        result = dict(claimed)
        definition["resolved_inputs"] = resolved_inputs
        dependency_outputs = []
        for dependency_id in definition["depends_on"]:
            dependency = by_external_id["workflow:" + dependency_id]
            dependency_output = json.loads(dependency["output_json"])
            dependency_outputs.append({
                "task_id": dependency_id,
                "name": dependency["name"],
                "text": dependency_output.get("text", ""),
                "artifacts": _task_artifacts(db, execution_id, dependency),
            })
        definition["dependency_outputs"] = dependency_outputs
        resume_state = json.loads(ready["output_json"] or "{}")
        definition["revision_feedback"] = resume_state.get("revision_feedback", "")
        definition["revision_artifacts"] = resume_state.get("revision_artifacts", [])
        if definition.get("interactive"):
            definition["interaction"] = resume_state.get("interaction", {})
        result["definition"] = definition
        result["resolved_inputs"] = resolved_inputs
        return result

def task_file_versions(task_run_id):
    """All archived source versions; resolve the active digest against the actual workspace."""
    with connection() as db:
        return [dict(row) for row in db.execute(
            "SELECT source_path, digest, artifact_id FROM artifact_sources WHERE task_run_id = ?",
            (task_run_id,),
        )]


def pause_skill_interaction(execution_id, task_run_id, session_id, message, turn, *,
                           active_artifact_ids=None, active_seconds=None, turn_artifact_id=None, protocol=None):
    """Suspend an interactive Skill or Agent Task between ACP prompt turns."""
    from orchestrator.adapters.agents.interaction import validate_session_id

    validate_session_id(session_id)
    if not isinstance(message, str) or not message.strip() or not isinstance(turn, int) or turn < 1:
        raise ValueError("Invalid interaction result.")
    with connection(write=True) as db:
        execution = db.execute("SELECT status FROM executions WHERE id = ?", (execution_id,)).fetchone()
        task = db.execute("SELECT * FROM task_runs WHERE id = ? AND execution_id = ? AND status = 'running' AND task_type = 'workflow_task'",
                          (task_run_id, execution_id)).fetchone()
        if not execution or execution["status"] != "running" or not task:
            raise Conflict("Interactive Task is no longer running.")
        definition = json.loads(task["input_json"])
        if not definition.get("interactive") or definition.get("type") not in {"skill", "agent"}:
            raise Conflict("Task is not allowed to pause for an interactive reply.")
        root = db.execute("SELECT * FROM task_runs WHERE id = ? AND status = 'running' AND task_type = 'workflow'",
                          (task["parent_id"],)).fetchone()
        if not root:
            raise Conflict("Workflow root is not running.")
        output = json.loads(task["output_json"] or "{}")
        previous = output.get("interaction", {})
        if turn != previous.get("turn", 0) + 1 or previous.get("session_id", session_id) != session_id:
            raise Conflict("Skill session or turn has changed.")
        state = {"session_id": session_id, "turn": turn}
        if protocol:
            state["protocol"] = protocol
        if active_seconds is not None:
            state["active_seconds"] = active_seconds
        pending = {"kind": "skill_interaction", "task_run_id": task_run_id,
                   "task_type": definition.get("type", "skill"),
                   "phase_id": definition["id"], "phase_name": task["name"],
                   "request_id": secrets.token_urlsafe(24), "turn": turn, "message": message,
                   "artifacts": [{"id": item["id"], "name": item["name"]}
                                 for item in db.execute("SELECT id, name FROM artifacts WHERE execution_id = ? AND task_run_id = ? ORDER BY id",
                                                        (execution_id, task_run_id))
                                 if active_artifact_ids is None or item["id"] in active_artifact_ids]}
        pending["turn_artifact_id"] = turn_artifact_id
        output.update(text=message, interaction=state)
        if active_artifact_ids is not None:
            output["active_artifact_ids"] = active_artifact_ids
        db.execute("UPDATE task_runs SET status = 'waiting', output_json = ? WHERE id = ?",
                   (json.dumps(output, ensure_ascii=False), task_run_id))
        db.execute("UPDATE task_runs SET status = 'waiting' WHERE id = ?", (root["id"],))
        db.execute("""UPDATE executions SET status = 'awaiting_input', pending_input_json = ?,
                   event_token_hash = '' WHERE id = ?""", (json.dumps(pending, ensure_ascii=False), execution_id))
        _event(db, execution_id, "execution.awaiting_input", pending, task_run_id)


def reply_skill_interaction(execution_id, task_run_id, request_id, response):
    response = str(response).strip()
    if not response or len(response) > 8000:
        raise ValueError("请输入 1–8000 字符的 Skill 回复。")
    with connection(write=True) as db:
        execution = db.execute("SELECT status, pending_input_json FROM executions WHERE id = ?", (execution_id,)).fetchone()
        if not execution or execution["status"] != "awaiting_input":
            raise Conflict("Execution is not waiting for a Skill reply.")
        pending = json.loads(execution["pending_input_json"] or "{}")
        if (pending.get("kind") != "skill_interaction" or pending.get("task_run_id") != task_run_id
                or not request_id or pending.get("request_id") != request_id):
            raise Conflict("确认请求已变化，请刷新页面后重新回复。")
        task = db.execute("SELECT * FROM task_runs WHERE id = ? AND execution_id = ? AND status = 'waiting'",
                          (task_run_id, execution_id)).fetchone()
        if not task or not json.loads(task["input_json"]).get("interactive"):
            raise Conflict("Interactive Task no longer exists.")
        root = db.execute("SELECT id FROM task_runs WHERE id = ? AND status = 'waiting'", (task["parent_id"],)).fetchone()
        if not root:
            raise Conflict("Workflow root is not waiting.")
        output = json.loads(task["output_json"])
        state = output.get("interaction", {})
        if not state.get("session_id") or state.get("turn") != pending.get("turn"):
            raise Conflict("Skill session is missing or changed.")
        state["reply"] = response
        db.execute("UPDATE task_runs SET status = 'queued', output_json = ? WHERE id = ?",
                   (json.dumps(output, ensure_ascii=False), task_run_id))
        db.execute("UPDATE task_runs SET status = 'queued' WHERE id = ?", (root["id"],))
        db.execute("""UPDATE executions SET status = 'queued', pending_input_json = '', event_token_hash = ''
                   WHERE id = ?""", (execution_id,))
        _event(db, execution_id, "skill.replied", {"turn": state["turn"], "response": response}, task_run_id)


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
            "artifacts": [{"id": item["id"], "name": item["name"]}
                          for item in _task_artifacts(db, execution_id, upstream)],
        }
        db.execute("UPDATE task_runs SET status = 'waiting' WHERE id IN (?, ?)", (task_run_id, root["id"]))
        db.execute("""UPDATE executions SET status = 'awaiting_input', pending_input_json = ?,
                   event_token_hash = '' WHERE id = ? AND status = 'running'""",
                   (json.dumps(pending, ensure_ascii=False), execution_id))
        _event(db, execution_id, "execution.awaiting_input",
               {key: value for key, value in pending.items() if key != "output"}, task_run_id)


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
        result = {"text": "人工确认意见：" + human_text + "\n\n已确认的上游结果：\n" + text,
                  "decision": "approve", "response": human_text,
                  "approved_task_run_id": upstream["id"]}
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
            output = row["output_json"] if reusable else _revision_state(row)
            if key == target:
                old_text = json.loads(upstream["output_json"]).get("text", "")
                output = json.dumps({"revision_feedback": "人工修改意见：\n" + human_text +
                                     "\n\n上一版输出：\n" + old_text,
                                     "revision_artifacts": _task_artifacts(db, execution_id, upstream)}, ensure_ascii=False)
            db.execute("""INSERT INTO task_runs
                (execution_id, external_id, name, parent_id, task_type, attempt, status,
                 input_json, output_json, resolved_inputs_json, started_at, ended_at, reused_from_task_run_id)
                VALUES (?, ?, ?, ?, 'workflow_task', ?, ?, ?, ?, ?, ?, ?, ?)""",
                (execution_id, row["external_id"], row["name"], new_root, next_attempt,
                 status, row["input_json"], output,
                 row["resolved_inputs_json"] if reusable else "[]",
                 row["started_at"] if reusable else None,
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


def _revision_state(task):
    output = json.loads(task["output_json"] or "{}")
    return json.dumps({key: output[key] for key in ("revision_feedback", "revision_artifacts") if key in output},
                      ensure_ascii=False)


def resume_execution(execution_id, decision, response="", *, gate_task_run_id):
    """Resolve exactly the approval Task Run that the human reviewed."""
    if decision not in {"approve", "revise"}:
        raise ValueError("decision must be 'approve' or 'revise'.")
    response = str(response).strip()
    if len(response) > 8000:
        raise ValueError("Human response must not exceed 8000 characters.")
    if decision == "revise" and not response:
        raise ValueError("Please provide revision feedback before returning the Task.")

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
        if pending.get("kind") != "approval":
            raise Conflict("旧版阶段确认不支持继续，请使用新 Workflow。")
        if pending.get("task_run_id") != gate_task_run_id:
            raise Conflict("确认请求已变化，请刷新页面后重新审核。")
        return _resume_approval(db, execution_id, pending, decision, response)


def _finish_agent_steps(db, task_run_id, status, error):
    db.execute(
        """WITH RECURSIVE descendants(id) AS (
               SELECT id FROM task_runs WHERE parent_id = ? AND task_type IN ('agent_step', 'skill_call')
               UNION ALL
               SELECT child.id FROM task_runs child JOIN descendants ON child.parent_id = descendants.id
               WHERE child.task_type IN ('agent_step', 'skill_call')
           )
           UPDATE task_runs SET status = ?, error = ?,
           ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now')
           WHERE id IN (SELECT id FROM descendants) AND status = 'running'""",
        (task_run_id, status, error),
    )


def complete_task_run(execution_id, task_run_id, output_text, *, interaction=None, active_artifact_ids=None, named_outputs=None):
    with connection(write=True) as db:
        execution = db.execute(
            "SELECT status FROM executions WHERE id = ?", (execution_id,)
        ).fetchone()
        if execution is None or execution["status"] != "running":
            raise Conflict("Execution is no longer running.")
        task = db.execute(
            """SELECT status, input_json FROM task_runs
               WHERE id = ? AND execution_id = ? AND task_type = 'workflow_task'""",
            (task_run_id, execution_id),
        ).fetchone()
        if task is None or task["status"] != "running":
            raise Conflict("Only a running Workflow Task can be completed.")
        if json.loads(task["input_json"]).get("type") == "approval":
            raise Conflict("Approval must be resolved by a human.")
        pending = db.execute(
            "SELECT pending_input_json FROM executions WHERE id = ?",
            (execution_id,),
        ).fetchone()["pending_input_json"]
        if pending:
            raise Conflict("Workflow Task cannot complete while human confirmation is pending.")
        db.execute(
            """UPDATE task_runs SET status = 'succeeded', output_json = ?,
               ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?""",
            (json.dumps({"text": output_text,
                         **({"interaction": interaction} if interaction else {}),
                         **({"active_artifact_ids": active_artifact_ids} if active_artifact_ids is not None else {}),
                         **({"named_outputs": named_outputs} if named_outputs is not None else {})},
                        ensure_ascii=False), task_run_id),
        )
        _finish_agent_steps(
            db, task_run_id, "cancelled", "Agent finished before reporting this step as complete."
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


def set_task_skill_snapshot(execution_id, task_run_id, snapshot):
    """Persist the fixed Skill snapshot before the Agent can report invocations."""
    if not isinstance(snapshot, dict) or snapshot.get("version") != 1:
        raise ValueError("Invalid Agent Task Skill snapshot.")
    entries = snapshot.get("skills")
    if not isinstance(entries, list):
        raise ValueError("Invalid Agent Task Skill snapshot entries.")
    names = [item.get("name") for item in entries if isinstance(item, dict)]
    if len(names) != len(entries):
        raise ValueError("Invalid Agent Task Skill snapshot entries.")

    with connection(write=True) as db:
        row = db.execute(
            """SELECT input_json FROM task_runs WHERE id = ? AND execution_id = ?
               AND task_type = 'workflow_task' AND status = 'running'""",
            (task_run_id, execution_id),
        ).fetchone()
        if row is None:
            raise Conflict("Agent Task is no longer running.")
        definition = json.loads(row["input_json"])
        if definition.get("type") != "agent" or names != definition.get("skills", []):
            raise ValueError("Skill snapshot does not match the Agent Task allowlist.")
        existing = definition.get("skill_snapshot")
        if existing is not None:
            if existing != snapshot:
                raise Conflict("Agent Task Skill snapshot has already been fixed.")
            return existing
        definition["skill_snapshot"] = snapshot
        db.execute(
            "UPDATE task_runs SET input_json = ? WHERE id = ? AND execution_id = ? AND status = 'running'",
            (json.dumps(definition, ensure_ascii=False), task_run_id, execution_id),
        )
        return snapshot


def record_agent_event(execution_id, event):
    event_type = event.get("event")
    supported = {
        "step_started", "step_completed", "step_failed",
        "skill_started", "skill_completed", "skill_failed",
        "log", "message",
    }
    if event_type not in supported:
        raise ValueError("Unsupported Agent event.")
    is_skill_event = event_type.startswith("skill_")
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
            """SELECT id, input_json FROM task_runs WHERE id = ? AND execution_id = ?
               AND task_type = 'workflow_task' AND status = 'running'""",
            (requested_task_id, execution_id),
        ).fetchone()
        if parent_task is None:
            raise Conflict("The referenced Workflow Task is not running.")
        definition = json.loads(parent_task["input_json"])
        if definition.get("type") == "approval":
            raise Conflict("Approval does not accept Agent events.")
        if is_skill_event and definition.get("type") != "agent":
            raise Conflict("Skill invocation events are only accepted from an Agent Task.")
        parent_task_id = parent_task["id"]
        task_run_id = parent_task_id
        external_id = (event.get("step_id") or "").strip()
        scoped_external_id = (
            f"skill:{parent_task_id}:{external_id}" if is_skill_event
            else f"agent:{parent_task_id}:{external_id}"
        )

        if event_type == "skill_started":
            if not external_id or not TASK_ID_PATTERN.fullmatch(external_id):
                raise ValueError("skill call id must contain 1 to 80 valid characters.")
            skill_name = (event.get("name") or "").strip()
            if skill_name not in definition.get("skills", []):
                raise ValueError(f"Skill '{skill_name}' is not in this Agent Task's allowed Skill list.")
            details = event.get("input", {})
            if not isinstance(details, dict):
                raise ValueError("Skill invocation metadata must be an object.")
            description = details.get("description", "")
            digest = details.get("sha256", "")
            if not isinstance(description, str) or len(description) > 2000:
                raise ValueError("Skill description is invalid.")
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ValueError("Skill digest is required and must be a SHA-256 hex digest.")
            tree_digest = details.get("tree_sha256", "")
            if not isinstance(tree_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", tree_digest):
                raise ValueError("Skill tree digest is required and must be a SHA-256 hex digest.")
            snapshot = definition.get("skill_snapshot") or {}
            snapshot_skills = snapshot.get("skills", []) if isinstance(snapshot, dict) else []
            expected = next(
                (item for item in snapshot_skills
                 if isinstance(item, dict) and item.get("name") == skill_name),
                None,
            )
            if (
                expected is None
                or description != expected.get("description", "")
                or digest != expected.get("sha256")
                or tree_digest != expected.get("tree_sha256")
            ):
                raise ValueError(
                    f"Skill '{skill_name}' invocation does not match the persisted Agent Task snapshot."
                )
            active_call = db.execute(
                """SELECT id FROM task_runs WHERE execution_id = ? AND external_id = ?
                   AND task_type = 'skill_call' AND status = 'running' LIMIT 1""",
                (execution_id, scoped_external_id),
            ).fetchone()
            if active_call is not None:
                raise Conflict(f"Skill call id '{external_id}' is already running.")
            attempt = db.execute(
                """SELECT COALESCE(MAX(attempt), 0) + 1 AS next_attempt FROM task_runs
                   WHERE execution_id = ? AND external_id = ?""",
                (execution_id, scoped_external_id),
            ).fetchone()["next_attempt"]
            task_run_id = db.execute(
                """INSERT INTO task_runs
                   (execution_id, external_id, name, parent_id, task_type, attempt,
                    status, input_json, started_at)
                   VALUES (?, ?, ?, ?, 'skill_call', ?, 'running', ?, STRFTIME('%Y-%m-%d %H:%M:%f', 'now'))""",
                (
                    execution_id, scoped_external_id, f"Skill · {skill_name}", parent_task_id, attempt,
                    json.dumps({
                        "skill": skill_name, "description": description,
                        "sha256": digest, "tree_sha256": tree_digest,
                    }, ensure_ascii=False),
                ),
            ).lastrowid

        elif event_type in {"skill_completed", "skill_failed"}:
            if not external_id or not TASK_ID_PATTERN.fullmatch(external_id):
                raise ValueError("skill call id must contain 1 to 80 valid characters.")
            task = db.execute(
                """SELECT * FROM task_runs WHERE execution_id = ? AND external_id = ?
                   AND task_type = 'skill_call' AND status = 'running'
                   ORDER BY attempt DESC LIMIT 1""",
                (execution_id, scoped_external_id),
            ).fetchone()
            if task is None:
                raise Conflict(f"Running Skill call '{external_id}' was not found.")
            task_run_id = task["id"]
            if event_type == "skill_completed":
                output = event.get("output", {})
                if not isinstance(output, dict):
                    raise ValueError("Skill completion output must be an object.")
                _finish_agent_steps(
                    db, task_run_id, "cancelled",
                    "Skill completed before reporting this nested step as complete.",
                )
                db.execute(
                    """UPDATE task_runs SET status = 'succeeded', output_json = ?,
                       ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?""",
                    (json.dumps(output, ensure_ascii=False), task_run_id),
                )
            else:
                error = (event.get("error") or "Agent reported Skill failure.")[:4000]
                _finish_agent_steps(db, task_run_id, "failed", error)
                db.execute(
                    """UPDATE task_runs SET status = 'failed', error = ?,
                       ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?""",
                    (error, task_run_id),
                )

        elif event_type == "step_started":
            if not external_id or len(external_id) > 120:
                raise ValueError("step_id must contain 1 to 120 characters.")
            name = (event.get("name") or external_id).strip()[:160]
            parent_id = parent_task_id
            parent_external_id = (event.get("parent_step_id") or "").strip()
            if parent_external_id:
                parent_keys = [f"agent:{parent_task_id}:{parent_external_id}"]
                if definition.get("type") == "agent":
                    parent_keys.insert(0, f"skill:{parent_task_id}:{parent_external_id}")
                parent = db.execute(
                    """SELECT id FROM task_runs WHERE execution_id = ? AND external_id IN (?, ?)
                       AND task_type IN ('agent_step', 'skill_call') ORDER BY attempt DESC LIMIT 1""",
                    (execution_id, parent_keys[0], parent_keys[-1]),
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

        elif event_type == "log":
            if external_id:
                candidates = [scoped_external_id]
                if definition.get("type") == "agent":
                    candidates.insert(0, f"skill:{parent_task_id}:{external_id}")
                task = db.execute(
                    """SELECT id FROM task_runs WHERE execution_id = ? AND external_id IN (?, ?)
                       AND task_type IN ('agent_step', 'skill_call')
                       ORDER BY attempt DESC LIMIT 1""",
                    (execution_id, candidates[0], candidates[-1]),
                ).fetchone()
                task_run_id = task["id"] if task else parent_task_id

        payload = dict(event)
        _event(db, execution_id, event_type, payload, task_run_id)
        return task_run_id


def _bounded_output_line(line):
    # Keep a structured ACP event valid even when it exceeds the log budget.
    if len(line) > 20000:
        try:
            payload = json.loads(line)
        except ValueError:
            payload = None
        if isinstance(payload, dict) and str(payload.get("type", "")).startswith("agent."):
            line = json.dumps({"type": payload["type"], "truncated": True,
                               "text": line[:4000]}, ensure_ascii=False)
        else:
            line = line[:20000]
    return line


def append_output(execution_id, task_run_id, line, *, event_token=None):
    return append_outputs(execution_id, task_run_id, [line], event_token=event_token)


def append_outputs(execution_id, task_run_id, lines, *, event_token=None):
    lines = [_bounded_output_line(line) for line in lines]
    with connection(write=True) as db:
        execution = db.execute(
            "SELECT status, event_token_hash FROM executions WHERE id = ?", (execution_id,)
        ).fetchone()
        if execution is None or execution["status"] != "running":
            return False
        if event_token is not None and execution["event_token_hash"] != _hash_token(event_token):
            return False
        task = db.execute("SELECT status FROM task_runs WHERE id = ? AND execution_id = ?",
                          (task_run_id, execution_id)).fetchone()
        if not task or task["status"] != "running":
            return False
        for line in lines:
            _event(db, execution_id, "agent.stream", {"line": line}, task_run_id)
        return True


def add_artifact(execution_id, task_run_id, name, path, media_type, size):
    return add_artifacts(execution_id, task_run_id, [(name, path, media_type, size)])[0]


def add_artifacts(execution_id, task_run_id, records, *, explicit=False):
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
        artifact_ids = [_insert_artifact(db, execution_id, task_run_id, *record) for record in records]
        if explicit and artifact_ids:
            db.executemany(
                "INSERT OR IGNORE INTO explicit_artifacts (artifact_id) VALUES (?)",
                [(artifact_id,) for artifact_id in artifact_ids],
            )
        return artifact_ids


def task_explicit_artifact_ids(task_run_id):
    with connection() as db:
        return [
            row["artifact_id"] for row in db.execute(
                """SELECT e.artifact_id FROM explicit_artifacts e
                   JOIN artifacts a ON a.id = e.artifact_id
                   WHERE a.task_run_id = ? ORDER BY e.artifact_id""",
                (task_run_id,),
            )
        ]


def _insert_artifact(db, execution_id, task_run_id, name, path, media_type, size, source_path=None, digest=None):
    if source_path is not None:
        existing = db.execute(
            "SELECT artifact_id FROM artifact_sources WHERE task_run_id = ? AND source_path = ? AND digest = ?",
            (task_run_id, source_path, digest),
        ).fetchone()
        if existing:
            Path(path).unlink(missing_ok=True)
            return existing["artifact_id"]
    artifact_id = db.execute(
        """INSERT INTO artifacts
           (execution_id, task_run_id, name, path, media_type, size)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (execution_id, task_run_id, name, str(path), media_type, size),
    ).lastrowid
    if source_path is not None:
        db.execute(
            "INSERT INTO artifact_sources (task_run_id, source_path, digest, artifact_id) VALUES (?, ?, ?, ?)",
            (task_run_id, source_path, digest, artifact_id),
        )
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
                """WITH RECURSIVE subtree(id) AS (
                       SELECT ?
                       UNION ALL
                       SELECT child.id FROM task_runs child JOIN subtree ON child.parent_id = subtree.id
                   )
                   UPDATE task_runs SET status = 'cancelled', error = 'Execution was cancelled by user.',
                   ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE id IN (SELECT id FROM subtree)
                   AND status IN ('queued', 'blocked', 'waiting', 'running')""",
                (root["id"],),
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




def is_execution_cancelling(execution_id, *, timeout=15):
    with connection(timeout=timeout) as db:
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
               AND task_type IN ('agent_step', 'skill_call') AND status = 'running'""",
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




def fail_task_run(execution_id, task_run_id, error, *, turn_seconds=None):
    error = str(error)[:4000]
    with connection(write=True) as db:
        execution = db.execute(
            "SELECT status FROM executions WHERE id = ?", (execution_id,)
        ).fetchone()
        if execution is None or execution["status"] != "running":
            raise Conflict("Execution is no longer running.")
        task = db.execute(
            """SELECT attempt, output_json FROM task_runs WHERE id = ? AND execution_id = ?
               AND task_type = 'workflow_task' AND status = 'running'""",
            (task_run_id, execution_id),
        ).fetchone()
        if task is None:
            raise Conflict("Only a running Workflow Task can fail.")
        output_json = task["output_json"]
        if turn_seconds is not None:
            output = json.loads(output_json or "{}")
            interaction = output.setdefault("interaction", {})
            interaction["active_seconds"] = interaction.get("active_seconds", 0) + turn_seconds
            output_json = json.dumps(output, ensure_ascii=False)
        db.execute(
            """UPDATE task_runs SET status = 'failed', error = ?, output_json = ?,
               ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?""",
            (error, output_json, task_run_id),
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
        pending_tasks = db.execute(
            """SELECT * FROM task_runs WHERE execution_id = ? AND attempt = ?
               AND task_type = 'workflow_task' AND status IN ('queued', 'blocked')""",
            (execution_id, task["attempt"]),
        ).fetchall()
        all_tasks = db.execute(
            """SELECT * FROM task_runs WHERE execution_id = ? AND attempt = ?
               AND task_type = 'workflow_task'""",
            (execution_id, task["attempt"]),
        ).fetchall()
        by_external_id = {
            row["external_id"].removeprefix("workflow:"): row for row in all_tasks
        }
        failed_task_id = db.execute(
            "SELECT external_id FROM task_runs WHERE id = ?", (task_run_id,)
        ).fetchone()["external_id"].removeprefix("workflow:")

        def source_depends_on_failed(source_id, visited=None):
            if source_id == failed_task_id:
                return True
            visited = visited or set()
            if source_id in visited:
                return False
            visited.add(source_id)
            source = by_external_id.get(source_id)
            if source is None:
                return False
            try:
                dependencies = json.loads(source["input_json"]).get("depends_on", [])
            except (TypeError, ValueError):
                return False
            return any(source_depends_on_failed(item, visited) for item in dependencies)

        for pending_task in pending_tasks:
            definition = json.loads(pending_task["input_json"] or "{}")
            missing = [
                binding for binding in definition.get("input_bindings", [])
                if source_depends_on_failed(binding.get("from_task", ""))
            ]
            if missing:
                details = "；".join(
                    f"缺少输入 '{binding['input']}'：上游 Task '{failed_task_id}' "
                    f"未能成功完成，无法提供输出 '{binding['output']}'。"
                    for binding in missing
                )
            else:
                details = "A previous Workflow Task failed."
            db.execute(
                """UPDATE task_runs SET status = 'cancelled', error = ?,
                   ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now')
                   WHERE id = ? AND status IN ('queued', 'blocked')""",
                (details, pending_task["id"]),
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
        # Child event IDs can be retried independently of the Workflow attempt.
        db.execute(
            """UPDATE task_runs SET status = 'failed', error = ?,
               ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now')
               WHERE execution_id = ? AND task_type IN ('agent_step', 'skill_call')
               AND status = 'running'""",
            (error, execution_id),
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
        # Legacy phase gates cannot be resumed safely under the atomic Task model.
        candidates = db.execute("""SELECT id, status, pending_input_json FROM executions
                                   WHERE status IN ('queued', 'awaiting_input')""").fetchall()
        for execution in candidates:
            try:
                pending = json.loads(execution["pending_input_json"] or "{}")
            except (TypeError, ValueError):
                pending = {}
            legacy = db.execute("""SELECT 1 FROM task_runs p JOIN task_runs t ON p.parent_id = t.id
                                   JOIN task_runs root ON t.parent_id = root.id
                                   WHERE p.execution_id = ? AND p.task_type = 'skill_phase'
                                   AND root.status IN ('queued', 'waiting') LIMIT 1""",
                                (execution["id"],)).fetchone()
            old_session_task = None
            for task in db.execute("""SELECT id, output_json FROM task_runs
                    WHERE execution_id = ? AND task_type = 'workflow_task'
                    AND status IN ('queued', 'waiting')""", (execution["id"],)):
                try:
                    state = json.loads(task["output_json"] or "{}").get("interaction", {})
                except (ValueError, AttributeError):
                    continue
                if isinstance(state, dict) and state.get("session_id") and state.get("protocol") != "acp":
                    old_session_task = task["id"]
                    break
            if (execution["status"] == "awaiting_input" and (not isinstance(pending, dict) or pending.get("kind") not in {"approval", "skill_interaction"})) or legacy or old_session_task is not None:
                error = ("旧 CLI 会话无法安全迁移至 ACP；请重试该 Task。" if old_session_task is not None
                         else "旧版 Skill 阶段执行已停止；请创建独立 Task Workflow 后重新执行。")
                db.execute("""UPDATE task_runs SET status = CASE WHEN status IN ('running', 'waiting') OR task_type = 'workflow' OR id = ?
                           THEN 'failed' ELSE 'cancelled' END, error = ?,
                           ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now')
                           WHERE execution_id = ? AND status IN ('queued', 'blocked', 'running', 'waiting')""",
                           (old_session_task, error, execution["id"]))
                db.execute("""UPDATE executions SET status = 'failed', error = ?, pending_input_json = '',
                           event_token_hash = '', ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?""",
                           (error, execution["id"]))
                _event(db, execution["id"], "execution.failed", {"error": error})
        interrupted = db.execute(
            "SELECT id, status FROM executions WHERE status IN ('running', 'cancelling')"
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
                       error = 'Worker stopped during this Agent step or Skill call.',
                       ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE execution_id = ?
                       AND task_type IN ('agent_step', 'skill_call') AND status = 'running'""",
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
                   error = 'Worker stopped during this execution.', pending_input_json = '',
                   event_token_hash = '', ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now') WHERE id = ?""",
                (execution["id"],),
            )
            _event(db, execution["id"], "execution.failed", {
                "error": "Worker stopped during this execution.",
            })


def _reject_legacy_gate_retry(db, execution_id, attempt):
    rows = db.execute("""SELECT input_json FROM task_runs WHERE execution_id = ?
                         AND attempt = ? AND task_type = 'skill_phase'""",
                      (execution_id, attempt)).fetchall()
    if any(json.loads(row["input_json"] or "{}").get("confirm_after") for row in rows):
        raise Conflict("旧版阶段确认不可重试，请创建独立 Approval Task 的 Workflow。")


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
        _reject_legacy_gate_retry(db, execution_id, latest_root["attempt"])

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
                output_json = _revision_state(previous)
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
                    status, input_json, output_json, resolved_inputs_json, error, started_at, ended_at,
                    reused_from_task_run_id)
                   VALUES (?, ?, ?, ?, 'workflow_task', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    execution_id,
                    previous["external_id"],
                    previous["name"],
                    root_id,
                    attempt,
                    status,
                    previous["input_json"],
                    output_json,
                    previous["resolved_inputs_json"] if task_id not in rerun_task_ids else "[]",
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
        _reject_legacy_gate_retry(db, execution_id, latest_root["attempt"])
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
            """SELECT e.* FROM executions e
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
               WHERE w.agent = 'workflow' AND w.deleted_at IS NULL
               GROUP BY w.id ORDER BY last_execution_at DESC, w.name"""
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        try:
            definition = json.loads(item["definition_json"])
            item["task_count"] = len(definition.get("tasks", [])) or 1
        except (TypeError, ValueError, AttributeError):
            item["task_count"] = 1
        result.append(item)
    return result


def get_execution(execution_id):
    with connection() as db:
        return db.execute(
            "SELECT * FROM executions WHERE id = ?",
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
            "SELECT status, workspace, managed_workspace, scratch_path FROM executions WHERE id = ?", (execution_id,)
        ).fetchone()
        check_execution_deletable(execution)
        workspace_path = execution["workspace"] if execution["managed_workspace"] else ""
        scratch_path = execution["scratch_path"]
        db.execute(
            "INSERT INTO deleted_executions (id, workspace_path, scratch_path) VALUES (?, ?, ?)",
            (execution_id, workspace_path, scratch_path),
        )
        db.execute("DELETE FROM artifacts WHERE execution_id = ?", (execution_id,))
        db.execute("DELETE FROM execution_events WHERE execution_id = ?", (execution_id,))
        db.execute("DELETE FROM task_runs WHERE execution_id = ?", (execution_id,))
        db.execute("DELETE FROM executions WHERE id = ?", (execution_id,))
    _purge_execution_files(execution_id, workspace_path, scratch_path)


def _purge_execution_files(execution_id, workspace_path="", scratch_path=""):
    failures = False
    targets = [("artifacts", DATA.resolve() / "artifacts" / str(execution_id))]
    if workspace_path:
        targets.append(("workspace", Path(workspace_path)))
    if scratch_path:
        targets.append(("scratch", Path(scratch_path)))
    for kind, directory in targets:
        try:
            if kind == "artifacts":
                parent = DATA.resolve() / "artifacts"
            else:
                if not directory.is_absolute() or not directory.name.startswith("run-"):
                    raise OSError("Unexpected managed directory path.")
                if kind == "scratch" and directory.parent.name != "scratch":
                    raise OSError("Unexpected scratch root.")
                # Persisted absolute paths remain valid if configuration changes.
                parent = directory.parent
            _remove_execution_directory(directory, parent)
        except (OSError, RuntimeError):
            failures = True
            logging.getLogger(__name__).warning(
                "Could not remove %s for deleted Execution #%s; will retry at startup.",
                kind, execution_id, exc_info=True,
            )
    if not failures:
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
        rows = db.execute(
            "SELECT * FROM task_runs WHERE execution_id = ? ORDER BY id",
            (execution_id,),
        ).fetchall()
    result = []
    public_fields = (
        "name", "from_task", "source_task_id", "source_task_run_id",
        "artifact_id", "artifact_name", "media_type", "size", "digest",
    )
    for row in rows:
        item = dict(row)
        # Snapshot paths are runtime metadata; keep them out of browser/API task payloads.
        try:
            definition = json.loads(item.get("input_json") or "{}")
            if isinstance(definition, dict) and "skill_snapshot" in definition:
                definition.pop("skill_snapshot", None)
                item["input_json"] = json.dumps(definition, ensure_ascii=False)
        except (TypeError, ValueError):
            pass
        try:
            resolved = json.loads(item.pop("resolved_inputs_json", "[]") or "[]")
        except (TypeError, ValueError):
            resolved = []
        item["resolved_inputs"] = [
            {key: value.get(key) for key in public_fields}
            for value in resolved if isinstance(value, dict)
        ]
        result.append(item)
    return result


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


def create_skill_review(review_id, skill_name, skill_path):
    with connection(write=True) as db:
        db.execute(
            """INSERT INTO skill_reviews (id, skill_name, skill_path, status)
               VALUES (?, ?, ?, 'queued')""",
            (review_id, skill_name, skill_path),
        )


def start_skill_review(review_id):
    with connection(write=True) as db:
        return db.execute(
            """UPDATE skill_reviews SET status = 'running',
               started_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now')
               WHERE id = ? AND status = 'queued'""",
            (review_id,),
        ).rowcount == 1


def finish_skill_review(review_id, result):
    with connection(write=True) as db:
        db.execute(
            """UPDATE skill_reviews SET status = 'succeeded', result_json = ?,
               ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now'), error = ''
               WHERE id = ? AND status = 'running'""",
            (json.dumps(result, ensure_ascii=False), review_id),
        )


def fail_skill_review(review_id, error):
    with connection(write=True) as db:
        db.execute(
            """UPDATE skill_reviews SET status = 'failed', error = ?,
               ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now')
               WHERE id = ? AND status IN ('queued', 'running')""",
            (str(error)[:4000], review_id),
        )


def get_skill_review(review_id):
    with connection() as db:
        row = db.execute("SELECT * FROM skill_reviews WHERE id = ?", (review_id,)).fetchone()
    if row is None:
        return None
    result = dict(row)
    try:
        result["result"] = json.loads(result.pop("result_json") or "{}")
    except (TypeError, ValueError):
        result["result"] = {}
    return result


def list_skill_reviews(skill_name, limit=5, *, offset=0):
    with connection() as db:
        rows = db.execute(
            """SELECT id, skill_name, status, error, created_at, started_at, ended_at, result_json
               FROM skill_reviews WHERE skill_name = ?
               ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?""",
            (skill_name, max(1, min(int(limit), 20)), offset),
        ).fetchall()
    results = []
    for row in rows:
        item = dict(row)
        try:
            item["result"] = json.loads(item.pop("result_json") or "{}")
        except (TypeError, ValueError):
            item["result"] = {}
        results.append(item)
    return results


def copy_completed_skill_review(review_id, skill_name, copy_id, copy_scope, copy_path):
    """Give a Lab copy its own report record with the original review timestamps."""
    with connection(write=True) as db:
        return db.execute(
            """INSERT INTO skill_reviews
                   (id, skill_name, skill_path, status, result_json, created_at, started_at, ended_at)
               SELECT ?, ?, ?, status, result_json, created_at, started_at, ended_at
               FROM skill_reviews WHERE id = ? AND skill_name = ? AND status = 'succeeded'""",
            (copy_id, copy_scope, copy_path, review_id, skill_name),
        ).rowcount == 1


def delete_installed_skill_reviews(review_ids, skill_name):
    ids = tuple(dict.fromkeys(review_ids))
    if not ids or skill_name.casefold().startswith("skill-lab:"):
        return False
    placeholders = ",".join("?" for _ in ids)
    predicate = f"skill_name = ? AND status IN ('succeeded', 'failed') AND id IN ({placeholders})"
    params = (skill_name, *ids)
    with connection(write=True) as db:
        if db.execute(f"SELECT COUNT(*) FROM skill_reviews WHERE {predicate}", params).fetchone()[0] != len(ids):
            return False
        db.execute(f"DELETE FROM skill_reviews WHERE {predicate}", params)
    return True


def skill_review_ids_if_idle(skill_name):
    """Return review IDs for an idle Skill scope, or None while a job is active."""
    with connection() as db:
        active = db.execute(
            """SELECT 1 FROM skill_reviews
               WHERE skill_name = ? AND status IN ('queued', 'running') LIMIT 1""",
            (skill_name,),
        ).fetchone()
        if active:
            return None
        rows = db.execute(
            "SELECT id FROM skill_reviews WHERE skill_name = ?",
            (skill_name,),
        ).fetchall()
    return [row["id"] for row in rows]


def delete_skill_reviews_if_idle(skill_name):
    """Delete a Skill Review scope only when it has no queued or running jobs."""
    with connection(write=True) as db:
        active = db.execute(
            """SELECT 1 FROM skill_reviews
               WHERE skill_name = ? AND status IN ('queued', 'running') LIMIT 1""",
            (skill_name,),
        ).fetchone()
        if active:
            return False
        db.execute("DELETE FROM skill_reviews WHERE skill_name = ?", (skill_name,))
    return True


def list_skill_review_ids(skill_name):
    with connection() as db:
        rows = db.execute(
            "SELECT id FROM skill_reviews WHERE skill_name = ?",
            (skill_name,),
        ).fetchall()
    return [row["id"] for row in rows]


def begin_skill_lab_cleanup(
    session_id, skill_name, source_filename, session_created_at, session_bytes, review_bytes,
):
    """Persist a cleanup intent before moving a session into its deletion tombstone."""
    with connection(write=True) as db:
        db.execute(
            """INSERT OR IGNORE INTO skill_lab_cleanup_records
               (session_id, skill_name, source_filename, session_created_at,
                session_bytes, review_bytes, status)
               VALUES (?, ?, ?, ?, ?, ?, 'pending')""",
            (
                session_id, skill_name, source_filename or "", session_created_at or "",
                max(0, int(session_bytes)), max(0, int(review_bytes)),
            ),
        )
        db.execute(
            """UPDATE skill_lab_cleanup_records
               SET skill_name = ?, source_filename = ?, session_created_at = ?,
                   session_bytes = ?, review_bytes = ?
               WHERE session_id = ? AND status = 'pending'""",
            (
                skill_name, source_filename or "", session_created_at or "",
                max(0, int(session_bytes)), max(0, int(review_bytes)), session_id,
            ),
        )
        row = db.execute(
            "SELECT * FROM skill_lab_cleanup_records WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    return dict(row) if row else None


def get_skill_lab_cleanup_record(session_id):
    with connection() as db:
        row = db.execute(
            "SELECT * FROM skill_lab_cleanup_records WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    if not row:
        return None
    result = dict(row)
    result["reclaimed_bytes"] = result["session_bytes"] + result["review_bytes"]
    return result


def complete_skill_lab_cleanup(session_id):
    with connection(write=True) as db:
        db.execute(
            """UPDATE skill_lab_cleanup_records
               SET status = 'completed',
                   completed_at = STRFTIME('%Y-%m-%dT%H:%M:%SZ', 'now')
               WHERE session_id = ? AND status = 'pending'""",
            (session_id,),
        )
        row = db.execute(
            "SELECT status FROM skill_lab_cleanup_records WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    return bool(row and row["status"] == "completed")


def cancel_skill_lab_cleanup(session_id):
    with connection(write=True) as db:
        db.execute(
            "DELETE FROM skill_lab_cleanup_records WHERE session_id = ? AND status = 'pending'",
            (session_id,),
        )


def list_pending_skill_lab_cleanup_records():
    with connection() as db:
        rows = db.execute(
            """SELECT * FROM skill_lab_cleanup_records
               WHERE status = 'pending' ORDER BY requested_at ASC"""
        ).fetchall()
    results = []
    for row in rows:
        item = dict(row)
        item["reclaimed_bytes"] = item["session_bytes"] + item["review_bytes"]
        results.append(item)
    return results


def recover_interrupted_skill_reviews():
    with connection(write=True) as db:
        db.execute(
            """UPDATE skill_reviews SET status = 'failed',
               error = 'Kestra Lite restarted before the AI Review completed.',
               ended_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now')
               WHERE status IN ('queued', 'running')"""
        )
