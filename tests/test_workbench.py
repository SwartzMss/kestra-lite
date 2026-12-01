from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from orchestrator.api.web import UI_DIR, app
from orchestrator.storage import store


class WorkbenchStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp_dir.name)
        self.patches = [
            patch.object(store, "DATA", self.data_dir),
            patch.object(store, "DB", self.data_dir / "workbench.sqlite3"),
        ]
        for item in self.patches:
            item.start()
        store.initialize()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp_dir.cleanup()

    def create_and_claim(self):
        execution_id = store.create_execution(
            "code-review",
            "Review the latest change and summarize findings.",
            str(self.data_dir),
            "trae",
        )
        execution = store.claim()
        self.assertEqual(execution["id"], execution_id)
        return execution

    def test_execution_registers_skill_workflow(self):
        execution = self.create_and_claim()
        row = store.get_execution(execution["id"])
        workflows = store.list_workflows()
        self.assertEqual(row["skill_name"], "code-review")
        self.assertEqual(row["agent"], "trae")
        self.assertEqual(row["status"], "running")
        self.assertEqual(len(workflows), 1)
        self.assertEqual(workflows[0]["skill_name"], "code-review")

    def test_agent_can_report_nested_steps_and_outputs(self):
        execution = self.create_and_claim()
        execution_id = execution["id"]
        root_id = execution["root_task_run_id"]

        self.assertTrue(store.authenticate_event(execution_id, execution["event_token"]))
        parent_id = store.record_agent_event(execution_id, {
            "event": "step_started", "step_id": "analyze", "name": "分析输入",
            "input": {"files": 3},
        })
        child_id = store.record_agent_event(execution_id, {
            "event": "step_started", "step_id": "inspect", "name": "检查关键文件",
            "parent_step_id": "analyze",
        })
        store.record_agent_event(execution_id, {
            "event": "step_completed", "step_id": "inspect",
            "output": {"findings": 2},
        })
        store.record_agent_event(execution_id, {
            "event": "step_completed", "step_id": "analyze",
            "output": {"scope": "module"},
        })
        store.complete_execution(execution_id, root_id, "Review completed.")

        tasks = store.get_task_runs(execution_id)
        by_external_id = {task["external_id"]: task for task in tasks}
        self.assertEqual(by_external_id["analyze"]["id"], parent_id)
        self.assertEqual(by_external_id["inspect"]["id"], child_id)
        self.assertEqual(by_external_id["inspect"]["parent_id"], parent_id)
        self.assertEqual(by_external_id["analyze"]["status"], "succeeded")
        self.assertEqual(by_external_id["inspect"]["status"], "succeeded")
        self.assertEqual(store.get_execution(execution_id)["status"], "succeeded")

    def test_event_token_is_rejected_after_execution_finishes(self):
        execution = self.create_and_claim()
        self.assertFalse(store.authenticate_event(execution["id"], "invalid"))
        store.complete_execution(execution["id"], execution["root_task_run_id"], "done")
        self.assertFalse(store.authenticate_event(execution["id"], execution["event_token"]))

    def test_failed_execution_retry_creates_a_new_agent_attempt(self):
        execution = self.create_and_claim()
        store.fail_execution(
            execution["id"], execution["root_task_run_id"], "temporary failure"
        )
        store.retry_execution(execution["id"])
        retried = store.claim()
        self.assertEqual(retried["id"], execution["id"])
        self.assertEqual(retried["root_task_run_id"], execution["root_task_run_id"] + 1)
        roots = [
            task for task in store.get_task_runs(execution["id"])
            if task["external_id"] == "__agent__"
        ]
        self.assertEqual([task["attempt"] for task in roots], [1, 2])

    def test_artifact_is_recorded_as_an_execution_event(self):
        execution = self.create_and_claim()
        artifact_id = store.add_artifact(
            execution["id"], execution["root_task_run_id"],
            "report.md", self.data_dir / "report.md", "text/markdown", 12,
        )
        self.assertGreater(artifact_id, 0)
        events = store.get_events(execution["id"])
        self.assertTrue(any(event["event_type"] == "artifact.created" for event in events))

    def test_web_assets_and_generic_routes_exist(self):
        self.assertTrue((UI_DIR / "templates" / "index.html").is_file())
        self.assertTrue((UI_DIR / "templates" / "detail.html").is_file())
        paths = {route.path for route in app.routes}
        expected = {
            "/", "/workflows", "/executions", "/executions/{execution_id}",
            "/api/executions/{execution_id}/events",
            "/api/executions/{execution_id}/snapshot",
            "/executions/{execution_id}/retry",
        }
        self.assertTrue(expected.issubset(paths))


if __name__ == "__main__":
    unittest.main()
