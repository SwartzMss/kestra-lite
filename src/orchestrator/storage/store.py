import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path


DATA = Path(os.environ.get("KESTRA_LITE_DATA", ".kestra-lite")).resolve()
DB = DATA / "runs.sqlite3"
FLOW_VERSION = "doc-review/1"
LABELS = {
    "snapshot": "固定代码版本",
    "wiki": "搜索 Wiki",
    "generate": "生成文档",
    "review": "人工审查",
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    mode TEXT NOT NULL,
    topic TEXT NOT NULL,
    ref TEXT NOT NULL,
    repo TEXT,
    wiki_api TEXT,
    flow_version TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    commit_sha TEXT,
    sources TEXT,
    version INTEGER NOT NULL DEFAULT 0,
    approved_version INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS steps (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs(id),
    kind TEXT NOT NULL,
    draft_version INTEGER NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    started_at TEXT,
    ended_at TEXT,
    UNIQUE (run_id, kind, draft_version, attempt)
);
CREATE TABLE IF NOT EXISTS drafts (
    run_id INTEGER NOT NULL REFERENCES runs(id),
    version INTEGER NOT NULL,
    body TEXT NOT NULL,
    PRIMARY KEY (run_id, version)
);
CREATE TABLE IF NOT EXISTS reviews (
    run_id INTEGER NOT NULL,
    version INTEGER NOT NULL,
    reviewer TEXT NOT NULL,
    decision TEXT NOT NULL,
    feedback TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (run_id, version),
    FOREIGN KEY (run_id, version) REFERENCES drafts(run_id, version)
);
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
    with connection() as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.executescript(SCHEMA)
        # Remove synthetic runs created by the retired Demo mode, including logs and dependent records.
        demo_steps = db.execute(
            "SELECT id FROM steps WHERE run_id IN (SELECT id FROM runs WHERE mode = 'demo')"
        ).fetchall()
        for step in demo_steps:
            (DATA / "logs" / f"{step['id']}.log").unlink(missing_ok=True)
        db.execute("DELETE FROM reviews WHERE run_id IN (SELECT id FROM runs WHERE mode = 'demo')")
        db.execute("DELETE FROM drafts WHERE run_id IN (SELECT id FROM runs WHERE mode = 'demo')")
        db.execute("DELETE FROM steps WHERE run_id IN (SELECT id FROM runs WHERE mode = 'demo')")
        db.execute("DELETE FROM runs WHERE mode = 'demo'")


def enqueue(db, run_id, kind, version=1, attempt=1):
    db.execute(
        "INSERT INTO steps (run_id, kind, draft_version, attempt, status) VALUES (?, ?, ?, ?, 'queued')",
        (run_id, kind, version, attempt),
    )


def create_run(topic, ref, repo, wiki_api):
    with connection(write=True) as db:
        run_id = db.execute(
            "INSERT INTO runs (mode, topic, ref, repo, wiki_api, flow_version) VALUES ('real', ?, ?, ?, ?, ?)",
            (topic, ref, repo, wiki_api, FLOW_VERSION),
        ).lastrowid
        enqueue(db, run_id, "snapshot")
        return run_id


def claim():
    with connection(write=True) as db:
        step = db.execute("SELECT * FROM steps WHERE status = 'queued' ORDER BY id LIMIT 1").fetchone()
        if step is None:
            return None
        db.execute("UPDATE steps SET status = 'running', started_at = CURRENT_TIMESTAMP WHERE id = ?", (step["id"],))
        db.execute("UPDATE runs SET status = 'running' WHERE id = ?", (step["run_id"],))
        run = db.execute("SELECT * FROM runs WHERE id = ?", (step["run_id"],)).fetchone()
        return step, run


def finish(step, output):
    run_id, kind, version = step["run_id"], step["kind"], step["draft_version"]
    with connection(write=True) as db:
        finish_step(db, step["id"], "succeeded")
        if kind == "snapshot":
            db.execute("UPDATE runs SET commit_sha = ?, status = 'queued' WHERE id = ?", (output, run_id))
            enqueue(db, run_id, "wiki")
        elif kind == "wiki":
            db.execute("UPDATE runs SET sources = ?, status = 'queued' WHERE id = ?", (json.dumps(output), run_id))
            enqueue(db, run_id, "generate", version)
        elif kind == "generate":
            db.execute("INSERT INTO drafts VALUES (?, ?, ?)", (run_id, version, output))
            db.execute("UPDATE runs SET version = ?, status = 'awaiting_review' WHERE id = ?", (version, run_id))
            db.execute(
                """INSERT INTO steps (run_id, kind, draft_version, status, started_at)
                   VALUES (?, 'review', ?, 'waiting', CURRENT_TIMESTAMP)""",
                (run_id, version),
            )
        else:
            raise ValueError(f"Unknown step: {kind}")


def finish_step(db, step_id, status, detail=""):
    db.execute(
        "UPDATE steps SET status = ?, detail = ?, ended_at = CURRENT_TIMESTAMP WHERE id = ?",
        (status, detail, step_id),
    )


def fail(step_id, run_id, detail):
    with connection(write=True) as db:
        finish_step(db, step_id, "failed", detail)
        db.execute("UPDATE runs SET status = 'failed' WHERE id = ?", (run_id,))


def recover_worker():
    with connection(write=True) as db:
        for step in db.execute("SELECT id, run_id FROM steps WHERE status = 'running'").fetchall():
            finish_step(db, step["id"], "failed", "Worker stopped during this attempt. Retry to run the step again.")
            db.execute("UPDATE runs SET status = 'failed' WHERE id = ?", (step["run_id"],))


def retry(run_id, step_id):
    with connection(write=True) as db:
        run = db.execute("SELECT status FROM runs WHERE id = ?", (run_id,)).fetchone()
        step = db.execute("SELECT * FROM steps WHERE run_id = ? ORDER BY id DESC LIMIT 1", (run_id,)).fetchone()
        if not run or not step or run["status"] != "failed" or step["id"] != step_id:
            raise Conflict("这个失败步骤已经变化，请刷新后重试。")
        enqueue(db, run_id, step["kind"], step["draft_version"], step["attempt"] + 1)
        db.execute("UPDATE runs SET status = 'queued' WHERE id = ?", (run_id,))


def review(run_id, version, reviewer, decision, feedback):
    with connection(write=True) as db:
        run = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if not run or run["status"] != "awaiting_review" or run["version"] != version:
            raise Conflict("这版草稿已无法审查，请刷新查看当前版本。")
        db.execute(
            "INSERT INTO reviews (run_id, version, reviewer, decision, feedback) VALUES (?, ?, ?, ?, ?)",
            (run_id, version, reviewer, decision, feedback),
        )
        step = db.execute(
            "SELECT id FROM steps WHERE run_id = ? AND kind = 'review' AND draft_version = ?",
            (run_id, version),
        ).fetchone()
        finish_step(db, step["id"], "succeeded", decision)
        if decision == "approve":
            db.execute("UPDATE runs SET approved_version = ?, status = 'approved' WHERE id = ?", (version, run_id))
        else:
            enqueue(db, run_id, "generate", version + 1)
            db.execute("UPDATE runs SET status = 'queued' WHERE id = ?", (run_id,))
