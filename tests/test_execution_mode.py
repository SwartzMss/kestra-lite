from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from orchestrator.api import web
from orchestrator.storage import store


class RealExecutionOnlyTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp_dir.name)
        self.patches = [
            patch.object(store, "DATA", self.data_dir),
            patch.object(store, "DB", self.data_dir / "runs.sqlite3"),
        ]
        for item in self.patches:
            item.start()
        store.initialize()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp_dir.cleanup()

    def test_new_runs_are_real_executions(self):
        run_id = store.create_run(
            "模块架构与核心流程",
            "main",
            "/workspace/project",
            "https://wiki.example/api.php",
        )
        with store.connection() as db:
            run = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            step = db.execute("SELECT * FROM steps WHERE run_id = ?", (run_id,)).fetchone()
        self.assertEqual(run["mode"], "real")
        self.assertEqual(run["repo"], "/workspace/project")
        self.assertEqual(run["wiki_api"], "https://wiki.example/api.php")
        self.assertEqual(step["kind"], "snapshot")
        self.assertEqual(step["status"], "queued")

    def test_initialize_removes_legacy_demo_runs_and_related_records(self):
        with store.connection(write=True) as db:
            run_id = db.execute(
                "INSERT INTO runs (mode, topic, ref, flow_version) VALUES ('demo', 'Fake order lookup', 'HEAD', ?)",
                (store.FLOW_VERSION,),
            ).lastrowid
            step_id = db.execute(
                "INSERT INTO steps (run_id, kind, draft_version, status) VALUES (?, 'generate', 1, 'succeeded')",
                (run_id,),
            ).lastrowid
            db.execute(
                "INSERT INTO drafts (run_id, version, body) VALUES (?, 1, 'fake draft')",
                (run_id,),
            )
            db.execute(
                "INSERT INTO reviews (run_id, version, reviewer, decision, feedback) VALUES (?, 1, 'Demo', 'approve', '')",
                (run_id,),
            )

        log_dir = self.data_dir / "logs"
        log_dir.mkdir()
        log_file = log_dir / f"{step_id}.log"
        log_file.write_text("synthetic demo log", encoding="utf-8")

        store.initialize()

        self.assertFalse(log_file.exists())
        with store.connection() as db:
            counts = {
                table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("runs", "steps", "drafts", "reviews")
            }
        self.assertEqual(counts, {"runs": 0, "steps": 0, "drafts": 0, "reviews": 0})

    def test_create_endpoint_rejects_missing_real_sources(self):
        with patch.object(web, "REPOSITORY", None), patch.object(web, "WIKI_API", None):
            with self.assertRaises(HTTPException) as raised:
                web.create(token=web.CSRF, topic="模块架构", ref="HEAD")
        self.assertEqual(raised.exception.status_code, 409)

    def test_create_endpoint_enqueues_real_run_without_mode_parameter(self):
        with patch.object(web, "REPOSITORY", "/workspace/project"), \
             patch.object(web, "WIKI_API", "https://wiki.example/api.php"), \
             patch.object(store, "create_run", return_value=42) as create_run:
            response = web.create(token=web.CSRF, topic="模块架构", ref="main")
        create_run.assert_called_once_with(
            "模块架构", "main", str(Path("/workspace/project").resolve()),
            "https://wiki.example/api.php",
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/runs/42")


if __name__ == "__main__":
    unittest.main()
