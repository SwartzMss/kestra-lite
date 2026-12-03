from pathlib import Path
from urllib.parse import unquote, urlsplit
import json
import io
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import nullcontext
import threading
import time
import unittest
from unittest.mock import call, patch

from orchestrator.adapters.agents.base import AgentExecutionCancelled
from orchestrator.adapters.agents.trae import TraeAdapter
from orchestrator.api.web import UI_DIR, app
from orchestrator.api import web as web_module
from orchestrator.api.execution_view import _duration_text, beijing_time, execution_overview, flow_view
from orchestrator.storage import store
from orchestrator.worker import execute, main as worker_main


class WorkbenchStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp_dir.name)
        self.patches = [
            patch.object(Path, "home", return_value=self.data_dir),
            patch.object(store, "DATA", self.data_dir),
            patch.object(store, "DB", self.data_dir / "workbench.sqlite3"),
        ]
        for item in self.patches:
            item.start()
        store.initialize()
        skill_names = (
            "code-review", "module-doc", "module-map", "skill-a", "skill-analyze",
            "skill-b", "skill-c", "skill-document", "skill-independent", "skill-map",
        )
        for skill_name in skill_names:
            skill_dir = self.data_dir / ".trae" / "skills" / skill_name
            skill_dir.mkdir(parents=True, exist_ok=True)
            (skill_dir / "SKILL.md").write_text(
                f"# {skill_name}\n",
                encoding="utf-8",
            )

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp_dir.cleanup()

    def create_single_task_execution(self, skill, prompt, workspace, agent="trae"):
        workflow_id = store.create_workflow(skill, [
            {"id": "run", "name": "执行 Skill", "skill": skill, "agent": agent, "prompt": prompt},
        ])
        return store.create_workflow_execution(workflow_id, workspace)

    def create_and_claim(self):
        execution_id = self.create_single_task_execution(
            "code-review",
            "Review the latest change and summarize findings.",
            str(self.data_dir),
            "trae",
        )
        execution = store.claim()
        self.assertEqual(execution["id"], execution_id)
        task = store.claim_next_task(execution_id)
        self.assertIsNotNone(task)
        return execution, task

    def test_terminal_task_closes_nested_agent_steps(self):
        for outcome, expected in (("complete", "cancelled"), ("fail", "failed")):
            with self.subTest(outcome=outcome):
                execution, task = self.create_and_claim()
                for step_id, parent in (("outer", None), ("inner", "outer")):
                    store.record_agent_event(execution["id"], {
                        "event": "step_started", "task_run_id": task["id"],
                        "step_id": step_id, "parent_step_id": parent,
                    })
                if outcome == "complete":
                    store.complete_task_run(execution["id"], task["id"], "done")
                    store.complete_execution(execution["id"], execution["root_task_run_id"], "done")
                else:
                    store.fail_task_run(execution["id"], task["id"], "failed")
                steps = [
                    row for row in store.get_task_runs(execution["id"])
                    if row["task_type"] == "agent_step"
                ]
                self.assertEqual([row["status"] for row in steps], [expected, expected])
                self.assertTrue(all(row["ended_at"] for row in steps))

    def test_worker_saves_separate_artifacts_for_case_distinct_task_ids(self):
        workflow_id = store.create_workflow("case-sensitive tasks", [
            {"id": task_id, "skill": "skill-a", "prompt": task_id}
            for task_id in ("A", "a")
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(self.data_dir))

        class FakeAdapter:
            def run(self, execution, on_output):
                return execution["prompt"]

        with patch("orchestrator.worker.get_agent_adapter", return_value=FakeAdapter()):
            execute(store.claim())

        artifacts = [
            row for row in store.get_artifacts(execution_id)
            if row["task_type"] == "workflow_task"
        ]
        self.assertEqual([Path(row["path"]).read_text(encoding="utf-8") for row in artifacts], ["A", "a"])
        self.assertEqual(len({row["path"].casefold() for row in artifacts}), 2)

    def test_web_rejects_missing_skill_before_creating_execution(self):
        from fastapi import HTTPException
        from orchestrator.skills import SkillNotFound

        with patch(
            "orchestrator.api.web.resolve_skill",
            side_effect=SkillNotFound("Skill was not found."),
        ):
            with self.assertRaises(HTTPException) as error:
                workflow_id = store.create_workflow("Missing", [
                    {"id": "run", "skill": "missing-skill", "prompt": "Run the missing skill."},
                ])
                web_module.create_workflow_execution(
                    workflow_id, web_module.CSRF,
                )

        self.assertEqual(error.exception.status_code, 422)
        self.assertEqual(store.list_executions(), [])

    def test_snapshot_paginates_events_after_execution_is_terminal(self):
        execution_id = self.create_single_task_execution(
            "code-review", "Generate a long event stream.", str(self.data_dir), "trae"
        )
        with store.connection(write=True) as db:
            for index in range(store.EVENT_PAGE_SIZE):
                store._event(db, execution_id, "test.event", {"index": index})

        first_page = store.snapshot(execution_id)
        self.assertEqual(len(first_page["events"]), store.EVENT_PAGE_SIZE)
        self.assertTrue(first_page["has_more_events"])
        second_page = store.snapshot(execution_id, first_page["events"][-1]["id"])
        self.assertEqual(len(second_page["events"]), 1)
        self.assertFalse(second_page["has_more_events"])

    def test_event_count_migration_backfills_existing_event_rows(self):
        execution_id = self.create_single_task_execution(
            "code-review", "Migrate event count.", str(self.data_dir), "trae"
        )
        with store.connection(write=True) as db:
            store._event(db, execution_id, "test.event", {"index": 1})
            db.execute("ALTER TABLE executions DROP COLUMN event_count")

        store.initialize()

        execution = store.get_execution(execution_id)
        self.assertEqual(execution["event_count"], 2)

    def test_event_retention_keeps_only_the_most_recent_events(self):
        execution_id = self.create_single_task_execution(
            "code-review", "Generate retained events.", str(self.data_dir), "trae"
        )
        total = store.MAX_EVENTS_PER_EXECUTION + store.EVENT_PRUNE_INTERVAL + 5
        with store.connection(write=True) as db:
            for index in range(total):
                store._event(db, execution_id, "test.event", {"index": index})

        events = store.get_events(execution_id, limit=store.MAX_EVENTS_PER_EXECUTION + 200)
        self.assertLessEqual(len(events), store.MAX_EVENTS_PER_EXECUTION)
        self.assertGreater(events[-1]["id"], events[0]["id"])

    def test_artifacts_are_scoped_to_a_running_task_and_include_attempt(self):
        execution, task = self.create_and_claim()
        artifact_path = self.data_dir / "report.md"
        artifact_path.write_text("report", encoding="utf-8")

        artifact_id = store.add_artifact(
            execution["id"], task["id"], "report.md", artifact_path,
            "text/markdown", artifact_path.stat().st_size,
        )
        artifact = next(
            row for row in store.get_artifacts(execution["id"])
            if row["id"] == artifact_id
        )
        self.assertEqual(artifact["attempt"], 1)
        self.assertEqual(artifact["task_type"], "workflow_task")

        store.complete_task_run(execution["id"], task["id"], "done")
        with self.assertRaisesRegex(store.Conflict, "running Workflow"):
            store.add_artifact(
                execution["id"], task["id"], "late.md", artifact_path,
                "text/markdown", artifact_path.stat().st_size,
            )

    def test_single_task_uses_normal_workflow(self):
        execution, task = self.create_and_claim()
        row = store.get_execution(execution["id"])
        workflows = store.list_workflows()
        self.assertEqual(row["skill_name"], "code-review")
        self.assertEqual(row["agent"], "workflow")
        self.assertEqual(row["status"], "running")
        self.assertEqual(task["definition"]["skill"], "code-review")
        self.assertEqual(len(workflows), 1)
        self.assertEqual(workflows[0]["name"], "code-review")
        self.assertEqual(workflows[0]["task_count"], 1)

    def test_agent_can_report_nested_steps_under_current_workflow_task(self):
        execution, task = self.create_and_claim()
        execution_id = execution["id"]
        root_id = execution["root_task_run_id"]
        task_id = task["id"]

        self.assertTrue(store.authenticate_event(execution_id, execution["event_token"]))
        parent_id = store.record_agent_event(execution_id, {
            "event": "step_started", "task_run_id": task_id,
            "step_id": "analyze", "name": "分析输入", "input": {"files": 3},
        })
        child_id = store.record_agent_event(execution_id, {
            "event": "step_started", "task_run_id": task_id,
            "step_id": "inspect", "name": "检查关键文件",
            "parent_step_id": "analyze",
        })
        store.record_agent_event(execution_id, {
            "event": "step_completed", "task_run_id": task_id,
            "step_id": "inspect", "output": {"findings": 2},
        })
        store.record_agent_event(execution_id, {
            "event": "step_completed", "task_run_id": task_id,
            "step_id": "analyze", "output": {"scope": "module"},
        })
        store.complete_task_run(execution_id, task_id, "Review completed.")
        store.complete_execution(execution_id, root_id, "Review completed.")

        tasks = store.get_task_runs(execution_id)
        by_external_id = {task["external_id"]: task for task in tasks}
        self.assertEqual(by_external_id[f"agent:{task_id}:analyze"]["id"], parent_id)
        self.assertEqual(by_external_id[f"agent:{task_id}:inspect"]["id"], child_id)
        self.assertEqual(by_external_id[f"agent:{task_id}:inspect"]["parent_id"], parent_id)
        self.assertEqual(by_external_id[f"workflow:run"]["status"], "succeeded")
        self.assertEqual(store.get_execution(execution_id)["status"], "succeeded")
        from starlette.requests import Request

        request = Request({"type": "http", "path": f"/executions/{execution_id}", "headers": []})
        flow_html = web_module.execution_detail(request, execution_id, tab="flow").body.decode("utf-8")
        self.assertEqual(flow_html.count('<span class="flow-node-kind">子步骤</span>'), 2)
        self.assertEqual(flow_html.count('<span class="flow-node-kind">Skill</span>'), 1)
        self.assertNotIn('<div class="flow-node-meta">', flow_html)

    def test_event_token_is_rejected_after_execution_finishes(self):
        execution, task = self.create_and_claim()
        store.complete_task_run(execution["id"], task["id"], "done")
        store.complete_execution(execution["id"], execution["root_task_run_id"], "done")
        self.assertFalse(store.authenticate_event(execution["id"], execution["event_token"]))

    def test_failed_execution_retry_recreates_workflow_task_attempt(self):
        execution, task = self.create_and_claim()
        store.fail_task_run(execution["id"], task["id"], "temporary failure")
        with store.connection(write=True) as db:
            db.execute(
                "UPDATE executions SET output_text = 'stale previous output' WHERE id = ?",
                (execution["id"],),
            )
        store.retry_execution(execution["id"])
        self.assertEqual(store.get_execution(execution["id"])["output_text"], "")
        retried = store.claim()
        self.assertEqual(retried["id"], execution["id"])
        self.assertEqual(retried["workflow_attempt"], 2)
        retried_task = store.claim_next_task(execution["id"])
        self.assertEqual(retried_task["attempt"], 2)
        roots = [
            row for row in store.get_task_runs(execution["id"])
            if row["external_id"] == "__workflow__"
        ]
        self.assertEqual([row["attempt"] for row in roots], [1, 2])

    def test_initialize_adds_task_reuse_metadata_to_existing_database(self):
        with store.connection(write=True) as db:
            db.execute("ALTER TABLE task_runs DROP COLUMN reused_from_task_run_id")

        store.initialize()

        with store.connection() as db:
            columns = {
                row["name"] for row in db.execute("PRAGMA table_info(task_runs)")
            }
        self.assertIn("reused_from_task_run_id", columns)

    def test_task_retry_reuses_successful_tasks_and_resumes_cancelled_tasks(self):
        workflow_id = store.create_workflow("task-retry-flow", [
            {"id": "map", "skill": "skill-map", "prompt": "Map", "depends_on": []},
            {"id": "analyze", "skill": "skill-analyze", "prompt": "Analyze", "depends_on": ["map"]},
            {"id": "document", "skill": "skill-document", "prompt": "Document", "depends_on": ["analyze"]},
            {"id": "independent", "skill": "skill-independent", "prompt": "Independent", "depends_on": []},
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(self.data_dir))
        store.claim()
        map_task = store.claim_next_task(execution_id)
        store.complete_task_run(execution_id, map_task["id"], "Map output")
        failed_task = store.claim_next_task(execution_id)
        self.assertEqual(failed_task["definition"]["id"], "analyze")
        store.fail_task_run(execution_id, failed_task["id"], "temporary failure")

        old_task_runs = {
            row["external_id"]: row
            for row in store.get_task_runs(execution_id)
            if row["task_type"] == "workflow_task" and row["attempt"] == 1
        }
        self.assertEqual(old_task_runs["workflow:independent"]["status"], "cancelled")

        self.assertEqual(store.retry_task_run(execution_id, failed_task["id"]), 2)
        retried_execution = store.claim()
        self.assertEqual(retried_execution["workflow_attempt"], 2)

        current_tasks = {
            row["external_id"]: row
            for row in store.get_task_runs(execution_id)
            if row["task_type"] == "workflow_task" and row["attempt"] == 2
        }
        self.assertEqual(current_tasks["workflow:map"]["status"], "succeeded")
        self.assertEqual(
            current_tasks["workflow:map"]["reused_from_task_run_id"],
            old_task_runs["workflow:map"]["id"],
        )
        self.assertEqual(
            json.loads(current_tasks["workflow:map"]["output_json"])["text"],
            "Map output",
        )
        self.assertEqual(current_tasks["workflow:analyze"]["status"], "queued")
        self.assertEqual(current_tasks["workflow:document"]["status"], "blocked")
        self.assertEqual(current_tasks["workflow:independent"]["status"], "queued")

        calls = []

        class FakeAdapter:
            def run(self, task_execution, on_output):
                calls.append({
                    "skill": task_execution["skill_name"],
                    "dependencies": task_execution["dependency_outputs"],
                })
                return f"output:{task_execution['skill_name']}"

        with patch("orchestrator.worker.get_agent_adapter", return_value=FakeAdapter()):
            execute(retried_execution)

        self.assertEqual(
            [call["skill"] for call in calls],
            ["skill-analyze", "skill-document", "skill-independent"],
        )
        self.assertEqual(calls[0]["dependencies"][0]["text"], "Map output")
        self.assertEqual(calls[1]["dependencies"][0]["text"], "output:skill-analyze")
        self.assertEqual(store.get_execution(execution_id)["status"], "succeeded")
        self.assertEqual(
            [
                row["status"] for row in store.get_task_runs(execution_id)
                if row["task_type"] == "workflow_task" and row["attempt"] == 2
            ],
            ["succeeded", "succeeded", "succeeded", "succeeded"],
        )
        events = store.get_events(execution_id)
        retry_event = next(
            row for row in events
            if row["event_type"] == "execution.task_retry_requested"
        )
        payload = json.loads(retry_event["payload_json"])
        self.assertEqual(payload["task_id"], "analyze")
        self.assertEqual(payload["rerun_task_ids"], ["analyze", "document", "independent"])
        self.assertEqual(payload["reused_task_ids"], ["map"])

    def test_task_retry_rejects_cancelled_and_stale_task_runs(self):
        workflow_id = store.create_workflow("invalid-task-retry", [
            {"id": "first", "skill": "skill-a", "prompt": "A", "depends_on": []},
            {"id": "second", "skill": "skill-b", "prompt": "B", "depends_on": ["first"]},
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(self.data_dir))
        store.claim()
        first = store.claim_next_task(execution_id)
        store.fail_task_run(execution_id, first["id"], "failed")
        second = next(
            row for row in store.get_task_runs(execution_id)
            if row["external_id"] == "workflow:second" and row["attempt"] == 1
        )
        with self.assertRaisesRegex(store.Conflict, "failed Task"):
            store.retry_task_run(execution_id, second["id"])

        store.retry_task_run(execution_id, first["id"])
        with self.assertRaises(store.Conflict):
            store.retry_task_run(execution_id, first["id"])

    def test_full_execution_retry_after_task_retry_recreates_every_task(self):
        workflow_id = store.create_workflow("full-retry-after-task-retry", [
            {"id": "first", "skill": "skill-a", "prompt": "A", "depends_on": []},
            {"id": "second", "skill": "skill-b", "prompt": "B", "depends_on": ["first"]},
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(self.data_dir))
        store.claim()
        first = store.claim_next_task(execution_id)
        store.complete_task_run(execution_id, first["id"], "A done")
        second = store.claim_next_task(execution_id)
        store.fail_task_run(execution_id, second["id"], "first failure")

        store.retry_task_run(execution_id, second["id"])
        store.claim()
        retried_second = store.claim_next_task(execution_id)
        store.fail_task_run(execution_id, retried_second["id"], "second failure")

        store.retry_execution(execution_id)
        full_retry = store.claim()
        self.assertEqual(full_retry["workflow_attempt"], 3)
        third_attempt = [
            row for row in store.get_task_runs(execution_id)
            if row["task_type"] == "workflow_task" and row["attempt"] == 3
        ]
        self.assertEqual(len(third_attempt), 2)
        self.assertTrue(all(row["status"] in {"queued", "blocked"} for row in third_attempt))
        self.assertTrue(all(row["reused_from_task_run_id"] is None for row in third_attempt))

    def test_artifact_is_recorded_as_an_execution_event(self):
        execution, task = self.create_and_claim()
        artifact_id = store.add_artifact(
            execution["id"], task["id"],
            "report.md", self.data_dir / "report.md", "text/markdown", 12,
        )
        self.assertGreater(artifact_id, 0)
        events = store.get_events(execution["id"])
        self.assertTrue(any(event["event_type"] == "artifact.created" for event in events))

    def test_workflow_scheduler_respects_dependencies_and_passes_outputs(self):
        workflow_id = store.create_workflow("模块分析", [
            {
                "id": "map",
                "name": "梳理主线",
                "skill": "module-map",
                "prompt": "梳理模块入口和主流程。",
                "depends_on": [],
            },
            {
                "id": "document",
                "name": "生成文档",
                "skill": "module-doc",
                "prompt": "根据上游结果生成模块文档。",
                "depends_on": ["map"],
            },
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(self.data_dir))
        execution = store.claim()

        self.assertEqual(execution["id"], execution_id)
        first = store.claim_next_task(execution_id)
        self.assertEqual(first["definition"]["id"], "map")
        self.assertEqual(first["status"], "running")
        blocked = {
            row["external_id"]: row["status"]
            for row in store.get_task_runs(execution_id)
            if row["task_type"] == "workflow_task"
        }
        self.assertEqual(blocked["workflow:document"], "blocked")

        store.complete_task_run(execution_id, first["id"], "入口为 main，主流程为 A -> B。")
        second = store.claim_next_task(execution_id)
        self.assertEqual(second["definition"]["id"], "document")
        self.assertEqual(
            second["definition"]["dependency_outputs"][0]["text"],
            "入口为 main，主流程为 A -> B。",
        )
        store.complete_task_run(execution_id, second["id"], "模块文档已生成。")
        self.assertIsNone(store.claim_next_task(execution_id))
        store.complete_execution(execution_id, execution["root_task_run_id"], "完成")
        self.assertEqual(store.get_execution(execution_id)["status"], "succeeded")

    def test_independent_tasks_run_before_join_task(self):
        workflow_id = store.create_workflow("并行依赖示例", [
            {"id": "a", "skill": "skill-a", "prompt": "A", "depends_on": []},
            {"id": "b", "skill": "skill-b", "prompt": "B", "depends_on": []},
            {"id": "c", "skill": "skill-c", "prompt": "C", "depends_on": ["a", "b"]},
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(self.data_dir))
        store.claim()
        first = store.claim_next_task(execution_id)
        self.assertEqual(first["definition"]["id"], "a")
        store.complete_task_run(execution_id, first["id"], "A done")
        second = store.claim_next_task(execution_id)
        self.assertEqual(second["definition"]["id"], "b")
        store.complete_task_run(execution_id, second["id"], "B done")
        third = store.claim_next_task(execution_id)
        self.assertEqual(third["definition"]["id"], "c")
        self.assertEqual(
            [item["task_id"] for item in third["definition"]["dependency_outputs"]],
            ["a", "b"],
        )

    def test_workflow_rejects_cycles_and_missing_dependencies(self):
        with self.assertRaisesRegex(ValueError, "循环依赖"):
            store.create_workflow("cycle", [
                {"id": "a", "skill": "skill-a", "prompt": "A", "depends_on": ["b"]},
                {"id": "b", "skill": "skill-b", "prompt": "B", "depends_on": ["a"]},
            ])
        with self.assertRaisesRegex(ValueError, "不存在"):
            store.create_workflow("missing", [
                {"id": "a", "skill": "skill-a", "prompt": "A", "depends_on": ["unknown"]},
            ])

    def test_failed_task_cancels_pending_dependents(self):
        workflow_id = store.create_workflow("失败流程", [
            {"id": "first", "skill": "skill-a", "prompt": "A", "depends_on": []},
            {"id": "next", "skill": "skill-b", "prompt": "B", "depends_on": ["first"]},
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(self.data_dir))
        store.claim()
        first = store.claim_next_task(execution_id)
        store.fail_task_run(execution_id, first["id"], "failed")
        rows = {
            row["external_id"]: row["status"]
            for row in store.get_task_runs(execution_id)
            if row["task_type"] == "workflow_task"
        }
        self.assertEqual(rows["workflow:first"], "failed")
        self.assertEqual(rows["workflow:next"], "cancelled")
        self.assertEqual(store.get_execution(execution_id)["status"], "failed")

    def test_worker_rejects_empty_final_output(self):
        execution_id = self.create_single_task_execution(
            "code-review", "Return a non-empty summary.", str(self.data_dir), "trae"
        )
        execution = store.claim()

        class EmptyOutputAdapter:
            def run(self, task_execution, on_output):
                return "  \n"

        with patch("orchestrator.worker.get_agent_adapter", return_value=EmptyOutputAdapter()):
            execute(execution)

        current = store.get_execution(execution_id)
        self.assertEqual(current["status"], "failed")
        self.assertIn("empty final message", current["error"])
        self.assertEqual(store.get_artifacts(execution_id), [])

    def test_worker_executes_a_multi_task_workflow(self):
        workflow_id = store.create_workflow("worker-flow", [
            {"id": "first", "skill": "skill-a", "prompt": "A", "depends_on": []},
            {"id": "second", "skill": "skill-b", "prompt": "B", "depends_on": ["first"]},
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(self.data_dir))
        execution = store.claim()
        calls = []

        class FakeAdapter:
            def run(self, task_execution, on_output):
                calls.append(task_execution)
                on_output(f"running {task_execution['skill_name']}")
                if task_execution["skill_name"] == "skill-b":
                    self.assert_dependency = task_execution["dependency_outputs"][0]["text"]
                return f"output:{task_execution['skill_name']}"

        with patch("orchestrator.worker.get_agent_adapter", return_value=FakeAdapter()):
            execute(execution)

        self.assertEqual([item["skill_name"] for item in calls], ["skill-a", "skill-b"])
        self.assertEqual(calls[1]["dependency_outputs"][0]["text"], "output:skill-a")
        self.assertEqual(store.get_execution(execution_id)["status"], "succeeded")
        self.assertTrue(any(a["name"] == "Final output" for a in store.get_artifacts(execution_id)))

    def test_worker_collects_only_changed_declared_files_for_each_task(self):
        workspace = self.data_dir / "workspace"
        reports = workspace / "reports"
        reports.mkdir(parents=True)
        (reports / "input.pdf").write_bytes(b"unchanged")
        rules = ["*.xlsx", "report.xlsx", "reports/*.pdf"]
        workflow_id = store.create_workflow("reports", [
            {"id": "first", "skill": "skill-a", "output_files": rules},
            {"id": "second", "skill": "skill-b", "output_files": rules, "depends_on": ["first"]},
        ])
        run = store.create_workflow_execution(workflow_id, str(workspace))
        downstream_files = []

        class Adapter:
            def run(self, task, on_output):
                if task["skill_name"] == "skill-a":
                    (workspace / "report.xlsx").write_bytes(b"first")
                    def report(path):
                        return web_module.receive_agent_event(
                            run, web_module.AgentEvent(event="artifact", task_run_id=task["task_run_id"], path=path),
                            authorization="Bearer " + task["event_token"],
                        )["artifact_id"]

                    report("report.xlsx")
                    (reports / "summary.pdf").write_bytes(b"draft")
                    report("reports/summary.pdf")
                    (workspace / "scratch.txt").write_text("temporary")
                    (reports / "summary.pdf").write_bytes(b"old")
                else:
                    downstream_files.extend(task["dependency_outputs"][0]["artifacts"])
                    path = reports / "summary.pdf"
                    old = path.stat()
                    path.write_bytes(b"new")
                    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
                return "done"

        with patch("orchestrator.worker.get_agent_adapter", return_value=Adapter()):
            execute(store.claim())
        self.assertEqual(store.get_execution(run)["status"], "succeeded")
        archives = store.get_artifacts(run)
        self.assertEqual([a["name"] for a in archives].count("report.xlsx"), 1)
        pdf = [a for a in archives if a["name"] == "reports/summary.pdf"]
        self.assertEqual({Path(a["path"]).read_bytes() for a in pdf}, {b"old", b"new"})
        self.assertEqual(len({a["task_run_id"] for a in pdf}), 2)
        self.assertFalse(any(a["name"] in {"scratch.txt", "reports/input.pdf"} for a in archives))
        self.assertEqual([a["name"] for a in downstream_files].count("report.xlsx"), 1)
        draft = next(a for a in downstream_files if a["name"] == "summary.pdf")
        self.assertEqual(Path(draft["path"]).read_bytes(), b"draft")
        self.assertIn("reports/summary.pdf", [a["name"] for a in downstream_files])
        self.assertEqual(len(list((store.DATA / "artifacts" / str(run)).iterdir())), len(archives))
        self.assertEqual(Path(web_module.download_artifact(run, pdf[0]["id"]).filename).name, "summary.pdf")

    @unittest.skipUnless(os.name == "nt", "Windows file handle validation")
    def test_archive_rejects_mismatched_open_handle_before_reading(self):
        from orchestrator import output_files

        workspace = self.data_dir / "workspace"
        workspace.mkdir()
        source = workspace / "report.xlsx"
        source.write_bytes(b"sample")
        archive = self.data_dir / "staging"
        with patch.object(output_files, "_windows_handle_path", return_value=self.data_dir / "other.xlsx"), \
                patch.object(output_files, "fingerprint") as read:
            with self.assertRaises(ValueError), output_files.archive_file(workspace, source, archive, source.name):
                self.fail("unexpected archive")
        read.assert_not_called()
        self.assertEqual(list(archive.iterdir()), [])

    def test_output_file_patterns_reject_paths_outside_workspace(self):
        for pattern in ["../secret", "/absolute/report.xlsx", r"C:\temp\file", r"..\file", "**/*.pdf"]:
            with self.subTest(pattern=pattern), self.assertRaises(ValueError):
                store.validate_workflow_tasks([{"id": "run", "skill": "skill-a", "output_files": [pattern]}])

    def test_deleted_workflow_blocks_launch_and_preserves_executions(self):
        execution, task = self.create_and_claim()
        workflow_id = execution["workflow_id"]
        path = self.data_dir / "notes.md"
        path.write_text("saved", encoding="utf-8")
        artifact = store.add_artifact(execution["id"], task["id"], "notes.md", path, "text/markdown", 5)
        events = [dict(event) for event in store.get_events(execution["id"])]
        store.delete_workflow(workflow_id)
        self.assertIsNone(store.get_workflow(workflow_id))
        self.assertNotIn(workflow_id, [row["id"] for row in store.list_workflows()])
        with self.assertRaises(store.Conflict):
            store.create_workflow_execution(workflow_id, str(self.data_dir))
        self.assertIn(execution["id"], [row["id"] for row in store.list_executions()])
        self.assertEqual(store.get_execution(execution["id"])["status"], "running")
        self.assertEqual([dict(event) for event in store.get_events(execution["id"])], events)
        self.assertEqual(web_module.download_artifact(execution["id"], artifact).path.read_text(), "saved")
        store.complete_task_run(execution["id"], task["id"], "ok")

    def test_artifact_size_label_uses_adaptive_units(self):
        for size, label in (
            (0, "0 B"),
            (1023, "1023 B"),
            (1024, "1 KB"),
            (5607, "5.48 KB"),
            (1024 ** 2 - 1, "1023.99 KB"),
            (1024 ** 2, "1 MB"),
            (1572864, "1.5 MB"),
            (1024 ** 3, "1 GB"),
            (1024 ** 4, "1 TB"),
        ):
            with self.subTest(size=size):
                self.assertEqual(web_module._artifact_size_label(size), label)

    def test_artifact_size_label_matches_initial_page_and_snapshot(self):
        from starlette.requests import Request

        execution, task = self.create_and_claim()
        path = self.data_dir / "report.md"
        path.write_bytes(b"x" * 5607)
        artifact_id = store.add_artifact(
            execution["id"], task["id"], path.name, path, "text/markdown", path.stat().st_size,
        )
        request = Request({"type": "http", "path": f"/executions/{execution['id']}", "headers": []})
        page = web_module.execution_detail(request, execution["id"], tab="outputs").body.decode("utf-8")
        self.assertIn("5.48 KB · 尝试 1", page)
        self.assertNotIn("5607 bytes", page)
        snapshot = json.loads(web_module.execution_snapshot(execution["id"]).body)
        artifact = next(a for a in snapshot["artifacts"] if a["id"] == artifact_id)
        self.assertEqual(artifact["size_label"], "5.48 KB")
        self.assertEqual(artifact["size"], 5607)
        self.assertEqual(store.get_artifact(execution["id"], artifact_id)["size"], 5607)

    def test_artifact_preview_renders_markdown_safely(self):
        execution, task = self.create_and_claim()
        path = self.data_dir / "report.md"
        path.write_text(
            "# Report\n\n| Name | Status |\n| --- | --- |\n| API | ready |"
            "\n\n~~~python\nprint('ok')\n~~~"
            "\n\n<script>alert(1)</script>\n\n[x](javascript:alert(1))",
            encoding="utf-8",
        )
        artifact_id = store.add_artifact(
            execution["id"], task["id"], "report.md", path, "text/markdown", path.stat().st_size,
        )
        payload = json.loads(web_module.preview_artifact(execution["id"], artifact_id).body)
        self.assertEqual(payload["kind"], "markdown")
        self.assertIn("<h1>Report</h1>", payload["html"])
        self.assertIn("<table>", payload["html"])
        self.assertIn("<pre><code", payload["html"])
        self.assertIn("&lt;script&gt;", payload["html"])
        self.assertNotIn("<script>", payload["html"])
        self.assertNotIn('href="javascript:', payload["html"])

    def test_artifact_preview_returns_plain_text_and_rejects_unsupported_types(self):
        execution, task = self.create_and_claim()
        text_path = self.data_dir / "notes.txt"
        text_path.write_text("line one\nline two", encoding="utf-8")
        text_id = store.add_artifact(
            execution["id"], task["id"], "notes.txt", text_path, "text/plain", text_path.stat().st_size,
        )
        payload = json.loads(web_module.preview_artifact(execution["id"], text_id).body)
        self.assertEqual(payload, {"kind": "text", "content": "line one\nline two", "html": None})

        csv_path = self.data_dir / "report.csv"
        csv_path.write_text("a,b\n1,2", encoding="utf-8")
        csv_id = store.add_artifact(
            execution["id"], task["id"], "report.csv", csv_path, "text/csv", csv_path.stat().st_size,
        )
        with self.assertRaises(Exception) as error:
            web_module.preview_artifact(execution["id"], csv_id)
        self.assertEqual(error.exception.status_code, 415)

    def test_artifact_preview_marks_supported_files_in_outputs_tab(self):
        from starlette.requests import Request

        execution, task = self.create_and_claim()
        markdown_path = self.data_dir / "draft.md"
        markdown_path.write_text("# Draft", encoding="utf-8")
        store.add_artifact(execution["id"], task["id"], "draft.md", markdown_path, "text/markdown", 7)
        csv_path = self.data_dir / "data.csv"
        csv_path.write_text("a,b", encoding="utf-8")
        store.add_artifact(execution["id"], task["id"], "data.csv", csv_path, "text/csv", 3)

        request = Request({"type": "http", "path": f"/executions/{execution['id']}", "headers": []})
        response = web_module.execution_detail(request, execution["id"], tab="outputs")
        page = response.body.decode("utf-8")
        self.assertIn("artifact-preview-toggle", page)
        self.assertIn("data-preview-url=", page)
        self.assertIn("draft.md", page)
        self.assertIn("data.csv", page)
        self.assertEqual(page.count('class="secondary artifact-preview-toggle"'), 1)

    def test_artifact_download_names(self):
        execution, task = self.create_and_claim()
        for archive, label, expected in (
            (f"task-run-{task['id']}.md", "草案/初稿 - 输出", "草案_初稿 - 输出.md"),
            ("final-output-attempt-2.md", "Final output", "最终结果.md"),
            ("ab01234567-report.csv", "report.csv", "report.csv"),
            ("ab01234567-notes.md", "notes.md", "notes.md"),
        ):
            with self.subTest(archive=archive):
                path = self.data_dir / archive
                path.write_text("sample", encoding="utf-8")
                artifact_id = store.add_artifact(execution["id"], task["id"], label, path,
                                                 "text/csv" if archive.endswith(".csv") else "text/markdown", 6)
                response = web_module.download_artifact(execution["id"], artifact_id)
                self.assertEqual(response.filename, expected)
                self.assertIn(expected, unquote(response.headers["content-disposition"]))

    def test_legacy_queued_execution_is_migrated(self):
        with store.connection(write=True) as db:
            workflow_id = db.execute(
                """INSERT INTO workflows (name, skill_name, agent, definition_json)
                   VALUES ('legacy', 'legacy-skill', 'trae', '{}')"""
            ).lastrowid
            execution_id = db.execute(
                """INSERT INTO executions
                   (workflow_id, workflow_name, skill_name, agent, workspace, prompt, status, event_token_hash)
                   VALUES (?, 'legacy', 'legacy-skill', 'trae', ?, 'old prompt', 'queued', '')""",
                (workflow_id, str(self.data_dir)),
            ).lastrowid
            db.execute(
                """INSERT INTO task_runs
                   (execution_id, external_id, name, task_type, status)
                   VALUES (?, '__agent__', 'Agent session', 'agent', 'queued')""",
                (execution_id,),
            )
            db.execute("ALTER TABLE executions DROP COLUMN event_count")
        store.initialize()
        rows = store.get_task_runs(execution_id)
        self.assertTrue(any(row["external_id"] == "__workflow__" for row in rows))
        self.assertTrue(any(row["external_id"] == "workflow:run" for row in rows))

    def test_legacy_failed_execution_migrates_and_remains_retryable(self):
        with store.connection(write=True) as db:
            workflow_id = db.execute(
                """INSERT INTO workflows (name, skill_name, agent, definition_json)
                   VALUES ('legacy-failed', 'legacy-failed-skill', 'trae', '{}')"""
            ).lastrowid
            execution_id = db.execute(
                """INSERT INTO executions
                   (workflow_id, workflow_name, skill_name, agent, workspace, prompt,
                    status, event_token_hash, error)
                   VALUES (?, 'legacy-failed', 'legacy-failed-skill', 'trae', ?,
                           'old prompt', 'failed', '', 'old failure')""",
                (workflow_id, str(self.data_dir)),
            ).lastrowid
            root_id = db.execute(
                """INSERT INTO task_runs
                   (execution_id, external_id, name, task_type, status, error)
                   VALUES (?, '__agent__', 'Agent session', 'agent', 'failed', 'old failure')""",
                (execution_id,),
            ).lastrowid
            db.execute(
                """INSERT INTO task_runs
                   (execution_id, external_id, name, parent_id, task_type, status, error)
                   VALUES (?, 'inspect', 'Inspect', ?, 'agent_step', 'failed', 'old step failure')""",
                (execution_id, root_id),
            )

        store.initialize()
        rows = store.get_task_runs(execution_id)
        workflow_root = next(row for row in rows if row["external_id"] == "__workflow__")
        workflow_task = next(row for row in rows if row["external_id"] == "workflow:run")
        legacy_step = next(row for row in rows if row["external_id"] == "inspect")
        self.assertEqual(workflow_root["status"], "failed")
        self.assertEqual(workflow_task["status"], "failed")
        self.assertEqual(legacy_step["parent_id"], workflow_task["id"])

        store.retry_execution(execution_id)
        retried = store.claim()
        task = store.claim_next_task(execution_id)
        self.assertEqual(retried["workflow_attempt"], 2)
        self.assertEqual(task["definition"]["prompt"], "old prompt")

    def test_worker_recovery_closes_running_task_and_agent_steps(self):
        execution, task = self.create_and_claim()
        store.record_agent_event(execution["id"], {
            "event": "step_started",
            "task_run_id": task["id"],
            "step_id": "inspect",
            "name": "检查文件",
        })
        store.recover_worker()
        rows = store.get_task_runs(execution["id"])
        states = {row["task_type"]: row["status"] for row in rows}
        self.assertEqual(states["workflow"], "failed")
        self.assertEqual(states["workflow_task"], "failed")
        agent_steps = [row for row in rows if row["task_type"] == "agent_step"]
        self.assertEqual(agent_steps[0]["status"], "failed")
        self.assertEqual(store.get_execution(execution["id"])["status"], "failed")

    def test_workflow_rejects_unknown_fields_instead_of_ignoring_typos(self):
        with self.assertRaisesRegex(ValueError, "不支持的字段"):
            store.create_workflow("invalid", [
                {
                    "id": "a",
                    "skill": "skill-a",
                    "prompt": "A",
                    "depends": ["missing"],
                },
            ])

    def test_trae_prompt_requires_the_resolved_skill_file(self):
        prompt = TraeAdapter._build_prompt({
            "task_name": "生成组件文档",
            "skill_name": "lp-component-docs",
            "skill_path": "/opt/trae/skills/lp-component-docs/SKILL.md",
            "prompt": "为组件生成文档。",
        }, "python event_cli.py")

        self.assertIn("/opt/trae/skills/lp-component-docs/SKILL.md", prompt)
        self.assertIn("必须先读取这个 SKILL.md", prompt)
        self.assertIn("以该 SKILL.md 所在目录为基准解析", prompt)
        self.assertIn("不要改用其他目录中的同名 Skill", prompt)

    def test_trae_prompt_includes_dependency_outputs(self):
        prompt = TraeAdapter._build_prompt({
            "task_name": "生成模块文档",
            "skill_name": "module-doc",
            "prompt": "根据上游结果生成文档。",
            "dependency_outputs": [{
                "task_id": "map",
                "name": "梳理模块主线",
                "text": "模块入口是 main，核心流程为 A -> B。",
            }],
        }, "python event_cli.py")
        self.assertIn("模块入口是 main", prompt)
        self.assertIn("梳理模块主线", prompt)

    def test_trae_adapter_runs_exec_and_captures_jsonl_and_final_message(self):
        class FakeStdin:
            def __init__(self):
                self.content = ""
                self.closed = False

            def write(self, value):
                self.content += value
                return len(value)

            def close(self):
                self.closed = True

        class FakeProcess:
            pid = 4321

            def __init__(self):
                self.stdin = FakeStdin()
                self.stdout = io.StringIO(
                    '{"type":"thread.started"}\n'
                    '{"type":"turn.completed"}\n'
                )

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

            def kill(self):
                raise AssertionError("A successful process must not be killed.")

        for requested_mode in ("read-only", "workspace-write"):
            with self.subTest(sandbox_mode=requested_mode, platform=os.name):
                process = FakeProcess()
                observed = {}
                output_lines = []
                prompt = "梳理模块入口、核心流程和关键接口。"

                def fake_popen(command, **kwargs):
                    observed["command"] = command
                    observed["cwd"] = kwargs["cwd"]
                    observed["env"] = kwargs["env"]
                    output_path = Path(
                        command[command.index("--output-last-message") + 1]
                    )
                    output_path.write_text("模块入口是 main。", encoding="utf-8")
                    return process

                with tempfile.TemporaryDirectory() as workspace, tempfile.TemporaryDirectory() as scratch:
                    expected_cwd = Path(workspace).resolve()
                    expected_scratch = Path(scratch).resolve()
                    with (
                        patch("orchestrator.adapters.agents.trae.shutil.which", return_value="/usr/bin/traecli"),
                        patch("orchestrator.adapters.agents.trae.subprocess.Popen", side_effect=fake_popen),
                    ):
                        result = TraeAdapter().run({
                            "id": 42,
                            "event_token": "event-token",
                            "task_run_id": 9,
                            "workspace": workspace,
                            "scratch_path": str(expected_scratch),
                            "skill_name": "module-map",
                            "prompt": prompt,
                            "sandbox_mode": requested_mode,
                        }, output_lines.append)

                command = observed["command"]
                self.assertEqual(
                    command[:8],
                    [
                        "/usr/bin/traecli", "--sandbox",
                        "danger-full-access" if os.name == "nt" else requested_mode,
                        "--ask-for-approval", "never", "exec", "--json",
                        "--skip-git-repo-check",
                    ],
                )
                self.assertIn("--output-last-message", command)
                self.assertEqual(command[-1], "-")
                self.assertEqual(observed["cwd"], expected_cwd)
                self.assertEqual(observed["env"]["KESTRA_LITE_EVENT_TOKEN"], "event-token")
                self.assertEqual(observed["env"]["KESTRA_LITE_TASK_RUN_ID"], "9")
                self.assertEqual(observed["env"]["KESTRA_WORKSPACE"], str(expected_cwd))
                self.assertEqual(observed["env"]["KESTRA_SCRATCH"], str(expected_scratch))
                self.assertIn(str(expected_cwd), process.stdin.content)
                self.assertIn(str(expected_scratch), process.stdin.content)
                self.assertIn("不要 clone 到 Workspace", process.stdin.content)
                self.assertIn("用户任务：\n" + prompt, process.stdin.content)
                self.assertIn("step-start --id", process.stdin.content)
                self.assertIn("event_cli.py", process.stdin.content)
                self.assertTrue(process.stdin.closed)
                self.assertEqual(
                    output_lines,
                    ['{"type":"thread.started"}', '{"type":"turn.completed"}'],
                )
                self.assertEqual(result, "模块入口是 main。")

    def test_trae_resume_and_progress_continuation_restate_scratch_contract(self):
        with tempfile.TemporaryDirectory() as workspace, tempfile.TemporaryDirectory() as scratch:
            workspace = str(Path(workspace).resolve())
            scratch = str(Path(scratch).resolve())
            execution = {
                "workspace": workspace, "scratch_path": scratch, "sandbox_mode": "workspace-write",
                "skill_name": "module-map", "prompt": "analyze", "interactive": True,
                "interaction": {"session_id": "session-123", "turn": 1, "reply": "确认"},
            }
            outputs = [
                ('{"status":"in_progress","message":"working"}', "session-123"),
                ('{"status":"completed","message":"done"}', "session-123"),
            ]
            with (
                patch("orchestrator.adapters.agents.trae.shutil.which", return_value="traecli"),
                patch.object(TraeAdapter, "_preflight", return_value="exec-option"),
                patch.object(TraeAdapter, "_run_cli", side_effect=outputs) as cli,
            ):
                result = TraeAdapter().run(execution, lambda line: None)
            self.assertEqual(result.status, "completed")
            self.assertEqual(cli.call_count, 2)
            for invocation in cli.call_args_list:
                args = invocation.args
                self.assertEqual(args[0]["scratch_path"], scratch)
                self.assertEqual(str(args[3]), workspace)
                self.assertIn(workspace, args[7])
                self.assertIn(scratch, args[7])
                self.assertIn("不要 clone 到 Workspace", args[7])

    def test_trae_adapter_reports_missing_cli_before_starting_process(self):
        with tempfile.TemporaryDirectory() as workspace:
            with (
                patch("orchestrator.adapters.agents.trae.shutil.which", return_value=None),
                patch("orchestrator.adapters.agents.trae.subprocess.Popen") as popen,
            ):
                with self.assertRaisesRegex(RuntimeError, "找不到 traecli"):
                    TraeAdapter().run({"workspace": workspace}, lambda line: None)

        popen.assert_not_called()

    def test_trae_adapter_reports_nonzero_exit_after_forwarding_jsonl(self):
        class FakeStdin:
            def write(self, value):
                return len(value)

            def close(self):
                pass

        class FakeProcess:
            pid = 4322

            def __init__(self):
                self.stdin = FakeStdin()
                self.stdout = io.StringIO('{"type":"turn.failed"}\n')

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def poll(self):
                return 7

            def wait(self, timeout=None):
                return 7

            def kill(self):
                raise AssertionError("An exited process must not be killed.")

        process = FakeProcess()
        output_lines = []

        with tempfile.TemporaryDirectory() as workspace:
            with (
                patch("orchestrator.adapters.agents.trae.shutil.which", return_value="traecli"),
                patch("orchestrator.adapters.agents.trae.subprocess.Popen", return_value=process),
            ):
                with self.assertRaisesRegex(RuntimeError, "exit code=7"):
                    TraeAdapter().run({
                        "id": 43,
                        "event_token": "event-token",
                        "task_run_id": 10,
                        "workspace": workspace,
                        "skill_name": "module-map",
                        "prompt": "梳理模块。",
                    }, output_lines.append)

        self.assertEqual(output_lines, ['{"type":"turn.failed"}'])

    def test_trae_adapter_terminates_process_when_task_times_out(self):
        class FakeProcess:
            pid = 1234

            def __init__(self):
                self.stopped = threading.Event()
                self.stdin = io.StringIO()
                self.stdout = self

            def __iter__(self):
                while not self.stopped.is_set():
                    time.sleep(0.005)
                    yield ""

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def poll(self):
                return -15 if self.stopped.is_set() else None

            def terminate(self):
                self.stopped.set()

            def kill(self):
                self.stopped.set()

            def wait(self, timeout=None):
                if not self.stopped.is_set():
                    raise TimeoutError("process is still running")
                return -15

        process = FakeProcess()
        with tempfile.TemporaryDirectory() as workspace:
            with (
                patch("orchestrator.adapters.agents.trae.shutil.which", return_value="traecli"),
                patch("orchestrator.adapters.agents.trae.subprocess.Popen", return_value=process),
                patch.object(
                    TraeAdapter, "_terminate_process",
                    side_effect=lambda child: child.terminate(),
                ),
            ):
                with self.assertRaisesRegex(TimeoutError, "0.01 秒"):
                    TraeAdapter().run({
                        "id": 1,
                        "event_token": "token",
                        "task_run_id": 1,
                        "workspace": workspace,
                        "skill_name": "demo",
                        "prompt": "do work",
                        "timeout_seconds": 0.01,
                    }, lambda line: None)

        self.assertTrue(process.stopped.is_set())

    def test_trae_adapter_terminates_process_when_cancel_requested(self):
        class FakeProcess:
            pid = 1234

            def __init__(self):
                self.stopped = threading.Event()
                self.stdin = io.StringIO()
                self.stdout = self

            def __iter__(self):
                while not self.stopped.is_set():
                    time.sleep(0.005)
                    yield ""

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def poll(self):
                return -15 if self.stopped.is_set() else None

            def terminate(self):
                self.stopped.set()

            def kill(self):
                self.stopped.set()

            def wait(self, timeout=None):
                if not self.stopped.is_set():
                    raise TimeoutError("process is still running")
                return -15

        process = FakeProcess()
        with tempfile.TemporaryDirectory() as workspace:
            with (
                patch("orchestrator.adapters.agents.trae.shutil.which", return_value="traecli"),
                patch("orchestrator.adapters.agents.trae.subprocess.Popen", return_value=process),
                patch.object(
                    TraeAdapter, "_terminate_process",
                    side_effect=lambda child: child.terminate(),
                ),
            ):
                with self.assertRaises(AgentExecutionCancelled):
                    TraeAdapter().run({
                        "id": 1,
                        "event_token": "token",
                        "task_run_id": 1,
                        "workspace": workspace,
                        "skill_name": "demo",
                        "prompt": "do work",
                        "should_cancel": lambda: True,
                    }, lambda line: None)

        self.assertTrue(process.stopped.is_set())

    @unittest.skipIf(os.name == "nt", "POSIX process-group behavior")
    def test_trae_termination_kills_remaining_process_group_after_parent_exits(self):
        class FakeProcess:
            pid = 1234

            def __init__(self):
                self.returncode = None

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                self.returncode = -signal.SIGTERM
                return self.returncode

            def terminate(self):
                self.returncode = -signal.SIGTERM

            def kill(self):
                self.returncode = -signal.SIGKILL

        process = FakeProcess()
        with patch("orchestrator.adapters.agents.trae.os.killpg") as killpg:
            TraeAdapter._terminate_process(process)

        self.assertEqual(
            killpg.call_args_list,
            [
                call(1234, signal.SIGTERM),
                call(1234, signal.SIGKILL),
            ],
        )

    @unittest.skipIf(os.name == "nt", "POSIX process-group behavior")
    def test_trae_termination_kills_group_when_leader_already_exited(self):
        class ExitedProcess:
            pid = 4321

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        process = ExitedProcess()
        with patch("orchestrator.adapters.agents.trae.os.killpg") as killpg:
            TraeAdapter._terminate_process(process)

        self.assertEqual(
            killpg.call_args_list,
            [
                call(4321, signal.SIGTERM),
                call(4321, signal.SIGKILL),
            ],
        )

    @unittest.skipIf(os.name == "nt", "POSIX process-group behavior")
    def test_trae_adapter_stops_descendant_holding_stdout_after_cli_exit(self):
        class ExitedWithChildProcess:
            pid = 4322

            def __init__(self):
                self.stopped = threading.Event()
                self.stdin = io.StringIO()
                self.stdout = self

            def __iter__(self):
                while not self.stopped.is_set():
                    time.sleep(0.005)
                    yield ""

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

            def terminate(self):
                self.stopped.set()

            def kill(self):
                self.stopped.set()

        process = ExitedWithChildProcess()

        def kill_group(pid, sig):
            process.stopped.set()

        with tempfile.TemporaryDirectory() as workspace:
            with (
                patch("orchestrator.adapters.agents.trae.shutil.which", return_value="traecli"),
                patch("orchestrator.adapters.agents.trae.subprocess.Popen", return_value=process),
                patch("orchestrator.adapters.agents.trae.os.killpg", side_effect=kill_group),
            ):
                with self.assertRaisesRegex(RuntimeError, "child processes kept its output stream open"):
                    TraeAdapter().run({
                        "id": 42,
                        "event_token": "token",
                        "task_run_id": 10,
                        "workspace": workspace,
                        "skill_name": "module-map",
                        "prompt": "梳理模块。",
                    }, lambda line: None)

        self.assertTrue(process.stopped.is_set())

    def test_worker_sigterm_handler_raises_interrupt_for_adapter_cleanup(self):
        from orchestrator.worker import _handle_sigterm

        with self.assertRaisesRegex(KeyboardInterrupt, "Worker received signal"):
            _handle_sigterm(signal.SIGTERM, None)

    def test_task_timeout_seconds_is_optional_and_bounded(self):
        valid = store.validate_workflow_tasks([
            {
                "id": "bounded",
                "skill": "skill-a",
                "prompt": "A",
                "timeout_seconds": 60,
            },
            {
                "id": "unbounded",
                "skill": "skill-b",
                "prompt": "B",
            },
        ])
        self.assertEqual(valid[0]["timeout_seconds"], 60)
        self.assertIsNone(valid[1]["timeout_seconds"])

        for invalid in (0, -1, 86401, True, "60"):
            with self.subTest(timeout_seconds=invalid):
                with self.assertRaisesRegex(ValueError, "timeout_seconds"):
                    store.validate_workflow_tasks([
                        {
                            "id": "invalid",
                            "skill": "skill-a",
                            "prompt": "A",
                            "timeout_seconds": invalid,
                        },
                    ])

    def test_claim_quarantines_queued_execution_without_queued_root_and_continues(self):
        broken_id = self.create_single_task_execution(
            "broken-skill", "This queue record is malformed.", str(self.data_dir), "trae"
        )
        with store.connection(write=True) as db:
            db.execute(
                """UPDATE task_runs SET status = 'failed'
                   WHERE execution_id = ? AND external_id = '__workflow__'""",
                (broken_id,),
            )

        valid_id = self.create_single_task_execution(
            "valid-skill", "This execution should still be claimed.", str(self.data_dir), "trae"
        )
        claimed = store.claim()

        self.assertEqual(claimed["id"], valid_id)
        broken = store.get_execution(broken_id)
        self.assertEqual(broken["status"], "failed")
        self.assertIn("no queued Workflow root", broken["error"])
        self.assertTrue(any(
            event["event_type"] == "execution.failed"
            for event in store.get_events(broken_id)
        ))

    def test_worker_retries_task_claim_after_transient_database_busy(self):
        execution_id = self.create_single_task_execution(
            "code-review", "Complete after a transient database lock.", str(self.data_dir), "trae"
        )
        execution = store.claim()
        original_claim_next_task = store.claim_next_task
        calls = {"count": 0}

        def transient_claim(current_execution_id):
            calls["count"] += 1
            if calls["count"] == 1:
                raise sqlite3.OperationalError("database is locked")
            return original_claim_next_task(current_execution_id)

        class SuccessfulAdapter:
            def run(self, task_execution, on_output):
                return "done"

        with (
            patch("orchestrator.worker.store.claim_next_task", side_effect=transient_claim),
            patch("orchestrator.worker.get_agent_adapter", return_value=SuccessfulAdapter()),
            patch("orchestrator.worker.time.sleep"),
        ):
            execute(execution)

        self.assertGreaterEqual(calls["count"], 3)
        self.assertEqual(store.get_execution(execution_id)["status"], "succeeded")

    def test_worker_retries_startup_recovery_after_transient_database_busy(self):
        original_recover = store.recover_worker
        calls = {"count": 0}

        def transient_recover():
            calls["count"] += 1
            if calls["count"] == 1:
                raise sqlite3.OperationalError("database is locked")
            return original_recover()

        with (
            patch("orchestrator.worker.store.initialize"),
            patch("orchestrator.worker.store.recover_worker", side_effect=transient_recover),
            patch("orchestrator.worker.single_worker", return_value=nullcontext()),
            patch("orchestrator.worker.store.claim", side_effect=KeyboardInterrupt),
            patch("orchestrator.worker.time.sleep"),
        ):
            with self.assertRaises(KeyboardInterrupt):
                worker_main()

        self.assertEqual(calls["count"], 2)

    def test_worker_main_retries_after_transient_claim_database_error(self):
        with (
            patch("orchestrator.worker.store.initialize"),
            patch("orchestrator.worker.single_worker", return_value=nullcontext()),
            patch("orchestrator.worker.store.recover_worker"),
            patch(
                "orchestrator.worker.store.claim",
                side_effect=[sqlite3.OperationalError("database is locked"), None],
            ) as claim,
            patch(
                "orchestrator.worker.time.sleep",
                side_effect=[None, KeyboardInterrupt],
            ) as sleep,
        ):
            with self.assertRaises(KeyboardInterrupt):
                worker_main()

        self.assertEqual(claim.call_count, 2)
        self.assertEqual(sleep.call_args_list[0].args, (1,))

    def test_queued_execution_can_be_cancelled_without_worker(self):
        execution_id = self.create_single_task_execution(
            "code-review", "Review the change.", str(self.data_dir), "trae"
        )
        self.assertEqual(store.request_cancel_execution(execution_id), "cancelled")
        self.assertEqual(store.get_execution(execution_id)["status"], "cancelled")
        self.assertIsNone(store.claim())
        task_statuses = [row["status"] for row in store.get_task_runs(execution_id)]
        self.assertTrue(task_statuses)
        self.assertTrue(all(status == "cancelled" for status in task_statuses))
        events = store.get_events(execution_id)
        self.assertTrue(any(row["event_type"] == "execution.cancelled" for row in events))

    def test_delete_execution_requires_terminal_state_and_does_not_reuse_id(self):
        execution, task = self.create_and_claim()
        execution_id = execution["id"]
        with self.assertRaises(store.Conflict):
            store.delete_execution(execution_id)

        original = self.data_dir / "original.txt"
        original.write_text("keep", encoding="utf-8")
        managed = self.data_dir / "artifacts" / str(execution_id) / "copy.txt"
        managed.parent.mkdir(parents=True)
        managed.write_text("keep", encoding="utf-8")
        store.add_artifact(execution_id, task["id"], "copy.txt", managed, "text/plain", 4)
        store.request_cancel_execution(execution_id)
        store.finish_cancel_execution(execution_id, execution["root_task_run_id"])

        store.delete_execution(execution_id)
        self.assertIsNone(store.get_execution(execution_id))
        self.assertFalse(store.get_task_runs(execution_id))
        self.assertFalse(store.get_events(execution_id))
        self.assertFalse(store.get_artifacts(execution_id))
        self.assertFalse(managed.exists())
        self.assertEqual(original.read_text(encoding="utf-8"), "keep")
        new_id = self.create_single_task_execution("code-review", "Run again.", str(self.data_dir), "trae")
        self.assertGreater(new_id, execution_id)

    def test_managed_workspace_runs_installed_script_and_cleans_up(self):
        source_skill = self.data_dir / ".trae" / "skills" / "code-review"
        (source_skill / "sample.txt").write_text("fixture", encoding="utf-8")
        source_file = self.data_dir / "project.txt"
        source_file.write_text("original", encoding="utf-8")

        workflow_id = store.create_workflow("Multi-skill workspace", [
            {"id": "first", "skill": "code-review", "prompt": "Review"},
            {"id": "second", "skill": "skill-a", "prompt": "Analyze"},
            {"id": "third", "skill": "code-review", "prompt": "Review again"},
        ])
        response = web_module.create_workflow_execution(
            workflow_id, web_module.CSRF,
        )
        execution_id = int(urlsplit(response.headers["location"]).path.rsplit("/", 1)[-1])
        self.assertEqual(response.headers["location"], f"/executions/{execution_id}?tab=flow")
        execution = store.claim()
        self.assertEqual(execution["id"], execution_id)
        self.assertEqual(execution["sandbox_mode"], "workspace-write")
        new_workspace = Path(execution["workspace"])
        self.assertTrue(new_workspace.parent.samefile(self.data_dir / "workspaces"))
        self.assertEqual(list(new_workspace.iterdir()), [])
        scratch = Path(execution["scratch_path"])
        self.assertEqual(scratch.parent, (self.data_dir / "scratch").resolve())
        self.assertEqual(scratch.name, new_workspace.name)
        self.assertFalse(scratch.is_relative_to(new_workspace))
        self.assertEqual(list(scratch.iterdir()), [])
        script = source_skill / "collect.py"
        script.write_text(
            "from pathlib import Path\n"
            "Path('report.txt').write_bytes(Path(__file__).with_name('sample.txt').read_bytes())",
            encoding="utf-8",
        )
        def run_script(context, record_output):
            installed = Path(context["skill_path"])
            self.assertEqual(Path(context["workspace"]), new_workspace)
            self.assertEqual(Path(context["scratch_path"]), scratch)
            (scratch / "source.txt").write_text("temporary", encoding="utf-8")
            if context["skill_name"] == "code-review":
                self.assertTrue(installed.samefile(source_skill / "SKILL.md"))
                subprocess.run([sys.executable, str(installed.with_name("collect.py"))],
                               cwd=context["workspace"], check=True)
            self.assertEqual((new_workspace / "report.txt").read_text(), "fixture")
            return "ok"

        with patch("orchestrator.worker.get_agent_adapter") as adapter:
            adapter.return_value.run.side_effect = run_script
            execute(execution)
        self.assertEqual(store.get_execution(execution_id)["status"], "succeeded")
        self.assertTrue((scratch / "source.txt").is_file())
        store.delete_execution(execution_id)
        self.assertFalse(new_workspace.exists())
        self.assertFalse(scratch.exists())
        self.assertEqual(source_file.read_text(encoding="utf-8"), "original")

    def test_managed_scratch_cleanup_is_independent_and_retried(self):
        workflow_id = store.create_workflow("scratch cleanup", [{"id": "run", "skill": "skill-a"}])
        response = web_module.create_workflow_execution(workflow_id, web_module.CSRF)
        execution_id = int(urlsplit(response.headers["location"]).path.rsplit("/", 1)[-1])
        execution = store.get_execution(execution_id)
        workspace = Path(execution["workspace"])
        scratch = Path(execution["scratch_path"])
        archive = self.data_dir / "artifacts" / str(execution_id)
        archive.mkdir(parents=True)
        (scratch / "locked.git").write_text("temporary", encoding="utf-8")
        store.request_cancel_execution(execution_id)
        remove = store._remove_execution_directory

        def locked(directory, parent):
            if directory == scratch:
                raise PermissionError("simulated Windows lock")
            return remove(directory, parent)

        with patch.object(store, "_remove_execution_directory", side_effect=locked):
            store.delete_execution(execution_id)
        self.assertFalse(workspace.exists())
        self.assertFalse(archive.exists())
        self.assertTrue(scratch.exists())
        with store.connection() as db:
            row = db.execute("SELECT * FROM deleted_executions WHERE id = ?", (execution_id,)).fetchone()
            self.assertEqual(row["cleanup_pending"], 1)
            self.assertEqual(row["scratch_path"], str(scratch))
        store.initialize()
        self.assertFalse(scratch.exists())
        with store.connection() as db:
            self.assertEqual(db.execute("SELECT cleanup_pending FROM deleted_executions WHERE id = ?", (execution_id,)).fetchone()[0], 0)

    def test_scratch_allocation_rolls_back_on_execution_insert_failure(self):
        workflow_id = store.create_workflow("scratch rollback", [{"id": "run", "skill": "skill-a"}])
        workspace = self.data_dir / "workspaces" / "run-rollback"
        workspace.mkdir(parents=True)
        with patch.object(store, "_insert_execution", side_effect=RuntimeError("insert failed")):
            with self.assertRaisesRegex(RuntimeError, "insert failed"):
                store.create_workflow_execution(workflow_id, str(workspace), sandbox_mode="workspace-write", managed_workspace=True)
        self.assertFalse((self.data_dir / "scratch" / workspace.name).exists())
        self.assertTrue(workspace.exists())

    def test_running_execution_cancel_waits_for_worker_finalization(self):
        execution, task = self.create_and_claim()
        store.record_agent_event(execution["id"], {
            "event": "step_started",
            "task_run_id": task["id"],
            "step_id": "inspect",
            "name": "检查文件",
        })

        self.assertEqual(
            store.request_cancel_execution(execution["id"]), "cancelling"
        )
        self.assertEqual(store.get_execution(execution["id"])["status"], "cancelling")
        self.assertFalse(store.authenticate_event(execution["id"], execution["event_token"]))
        self.assertIsNone(store.claim_next_task(execution["id"]))
        self.assertFalse(
            store.complete_execution(execution["id"], execution["root_task_run_id"], "late output")
        )
        with self.assertRaises(store.Conflict):
            store.complete_task_run(execution["id"], task["id"], "late output")

        self.assertTrue(
            store.finish_cancel_execution(execution["id"], execution["root_task_run_id"])
        )
        self.assertEqual(store.get_execution(execution["id"])["status"], "cancelled")
        statuses = [row["status"] for row in store.get_task_runs(execution["id"])]
        self.assertTrue(all(status == "cancelled" for status in statuses))
        self.assertFalse(
            store.finish_cancel_execution(execution["id"], execution["root_task_run_id"])
        )

    def test_worker_stops_workflow_when_active_task_requests_cancellation(self):
        workflow_id = store.create_workflow("cancel-flow", [
            {"id": "first", "skill": "skill-a", "prompt": "A", "depends_on": []},
            {"id": "second", "skill": "skill-b", "prompt": "B", "depends_on": ["first"]},
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(self.data_dir))
        execution = store.claim()
        calls = []

        class CancellingAdapter:
            def run(self, task_execution, on_output):
                calls.append(task_execution["skill_name"])
                store.request_cancel_execution(execution_id)
                return "This output must not be committed."

        with patch("orchestrator.worker.get_agent_adapter", return_value=CancellingAdapter()):
            execute(execution)

        self.assertEqual(calls, ["skill-a"])
        self.assertEqual(store.get_execution(execution_id)["status"], "cancelled")
        task_states = {
            row["external_id"]: row["status"]
            for row in store.get_task_runs(execution_id)
            if row["task_type"] == "workflow_task"
        }
        self.assertEqual(task_states["workflow:first"], "cancelled")
        self.assertEqual(task_states["workflow:second"], "cancelled")
        self.assertFalse(any(item["name"] == "Final output" for item in store.get_artifacts(execution_id)))

    def test_worker_passes_task_timeout_to_agent_adapter(self):
        workflow_id = store.create_workflow("timeout-flow", [
            {
                "id": "bounded",
                "skill": "skill-a",
                "prompt": "A",
                "depends_on": [],
                "timeout_seconds": 15,
            },
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(self.data_dir))
        execution = store.claim()
        observed = {}

        class TimeoutAdapter:
            def run(self, task_execution, on_output):
                observed["timeout_seconds"] = task_execution["timeout_seconds"]
                raise TimeoutError("Task 超时：运行时间超过 15 秒。")

        with patch("orchestrator.worker.get_agent_adapter", return_value=TimeoutAdapter()):
            execute(execution)

        self.assertEqual(observed["timeout_seconds"], 15)
        self.assertEqual(store.get_execution(execution_id)["status"], "failed")
        task = next(
            row for row in store.get_task_runs(execution_id)
            if row["task_type"] == "workflow_task"
        )
        self.assertEqual(task["status"], "failed")
        self.assertIn("15 秒", task["error"])

    def test_worker_recovery_finalizes_pending_cancellation(self):
        execution, task = self.create_and_claim()
        store.request_cancel_execution(execution["id"])
        store.recover_worker()
        self.assertEqual(store.get_execution(execution["id"])["status"], "cancelled")
        self.assertTrue(
            all(row["status"] == "cancelled" for row in store.get_task_runs(execution["id"]))
        )


    def test_workflow_launch_redirects_to_flow_but_history_defaults_to_overview(self):
        from starlette.requests import Request

        workflow_id = store.create_workflow("ui-flow", [
            {"id": "first", "skill": "skill-a", "prompt": "A", "depends_on": []},
        ])
        response = web_module.create_workflow_execution(
            workflow_id, web_module.CSRF
        )
        execution_id = int(urlsplit(response.headers["location"]).path.rsplit("/", 1)[-1])
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], f"/executions/{execution_id}?tab=flow")
        request = Request({"type": "http", "path": f"/executions/{execution_id}", "headers": []})
        history = web_module.execution_detail(request, execution_id)
        self.assertEqual(history.status_code, 200)
        self.assertNotIn("task_input", history.context)
        self.assertEqual(history.context["tab"], "overview")
        overview_html = history.body.decode("utf-8")
        self.assertIn("尚未开始", overview_html)
        self.assertIn("执行摘要", overview_html)
        self.assertIn("任务进度", overview_html)
        self.assertNotIn("任务输入", overview_html)
        self.assertNotIn("执行 Workflow：ui-flow", overview_html)
        flow = web_module.execution_detail(request, execution_id, tab="flow")
        self.assertEqual(flow.context["tab"], "flow")
        flow_html = flow.body.decode("utf-8")
        self.assertIn(f'/executions/{execution_id}?tab=flow', flow_html)
        self.assertIn("<h3>输入</h3>", flow_html)
        self.assertIn("<dt>Prompt</dt>", flow_html)
        self.assertIn("<dd>A</dd>", flow_html)
        self.assertIn('<span class="flow-node-kind">Skill</span>', flow_html)
        self.assertNotIn('<div class="flow-node-meta">', flow_html)

    def test_confirm_and_retry_redirect_to_flow(self):
        for decision in ("approve", "revise"):
            with self.subTest(decision=decision), patch.object(store, "resume_execution"):
                response = web_module.confirm_execution(42, web_module.CSRF, decision, "", 9)
                store.resume_execution.assert_called_once_with(42, decision, "", gate_task_run_id=9)
                self.assertEqual(response.status_code, 303)
                self.assertEqual(response.headers["location"], "/executions/42?tab=flow")
        with patch.object(store, "retry_execution"):
            response = web_module.retry_execution(42, web_module.CSRF)
            self.assertEqual(response.headers["location"], "/executions/42?tab=flow")
        with patch.object(store, "retry_task_run"):
            response = web_module.retry_task_run(42, 9, web_module.CSRF)
            self.assertEqual(response.headers["location"], "/executions/42?tab=flow")

    def test_cancel_redirects_to_flow(self):
        with patch.object(store, "request_cancel_execution"):
            response = web_module.cancel_execution(42, web_module.CSRF)
            self.assertEqual(response.status_code, 303)
            self.assertEqual(response.headers["location"], "/executions/42?tab=flow")

    def test_ui_formats_durations_as_hours_minutes_and_whole_seconds(self):
        for seconds, expected in [
            (0, "0s"), (0.325, "< 1s"), (5.381, "5s"),
            (59.999, "59s"), (60, "1m"), (84.227, "1m 24s"),
            (120, "2m"), (185.721, "3m 5s"), (3600, "1h"),
            (3725.123, "1h 2m 5s"), (86400, "24h"),
        ]:
            with self.subTest(seconds=seconds):
                self.assertEqual(_duration_text(seconds), expected)
        self.assertEqual(beijing_time("2026-12-02T01:39:59.735Z"), "2026-12-02 09:39:59")
        self.assertEqual(beijing_time("2026-12-02 01:39:59.735"), "2026-12-02 09:39:59")

    def test_flow_and_overview_share_second_precision_labels(self):
        execution, task = self.create_and_claim()
        execution_id = execution["id"]
        started_at = "2026-12-02 01:39:59.735"
        ended_at = "2026-12-02 01:41:23.962"
        with store.connection(write=True) as db:
            db.execute("UPDATE executions SET started_at = ?, ended_at = ?, status = 'succeeded' WHERE id = ?",
                       (started_at, ended_at, execution_id))
            db.execute("UPDATE task_runs SET started_at = ?, ended_at = ?, status = 'succeeded' WHERE execution_id = ?",
                       (started_at, ended_at, execution_id))
        execution = store.get_execution(execution_id)
        task_runs = store.get_task_runs(execution_id)
        summary = execution_overview(execution, task_runs)
        self.assertEqual(summary["elapsed_label"], "1m 24s")
        flow = flow_view(execution, task_runs)
        self.assertEqual(flow["rows"][0]["duration_label"], "1m 24s")
        self.assertAlmostEqual(flow["rows"][0]["duration"], 84.227, places=3)
        self.assertEqual(flow["ticks"][-1][1], "1m 24s")
        html = web_module.templates.get_template("execution_flow.html").render(execution=execution, flow=flow)
        self.assertIn("开始于 2026-12-02 09:39:59", html)
        self.assertIn("结束于 2026-12-02 09:41:23", html)
        self.assertNotIn("北京时间", html)
        self.assertNotIn("09:39:59.735", html)
        self.assertNotIn("09:41:23.962", html)
        snapshot = json.loads(web_module.execution_snapshot(execution_id, view="overview").body)
        self.assertEqual(snapshot["overview"]["elapsed_label"], "1m 24s")

    def test_independent_approval_does_not_run_agent_and_passes_outputs(self):
        workflow = store.create_workflow("atomic", [
            {"id": "collect", "type": "skill", "skill": "skill-a", "prompt": "Collect"},
            {"id": "review", "type": "approval", "depends_on": ["collect"]},
            {"id": "write", "type": "skill", "skill": "skill-b", "prompt": "Write", "depends_on": ["review"]},
        ])
        execution_id = store.create_workflow_execution(workflow, str(self.data_dir))
        calls = []
        class FakeAdapter:
            def run(self, execution, on_output):
                calls.append(execution)
                return "result-" + execution["skill_name"]
        with patch("orchestrator.worker.get_agent_adapter", return_value=FakeAdapter()):
            execute(store.claim())
            self.assertEqual(store.get_execution(execution_id)["status"], "awaiting_input")
            self.assertEqual([call["skill_name"] for call in calls], ["skill-a"])
            self.assertEqual(json.loads(store.get_execution(execution_id)["pending_input_json"])["kind"], "approval")
            gate = json.loads(store.get_execution(execution_id)["pending_input_json"])
            self.assertTrue(gate["artifacts"])
            store.recover_worker()
            self.assertEqual(store.get_execution(execution_id)["status"], "awaiting_input")
            store.resume_execution(execution_id, "approve", "确认意见", gate_task_run_id=gate["task_run_id"])
            execute(store.claim())
        self.assertEqual(store.get_execution(execution_id)["status"], "succeeded")
        self.assertEqual([call["skill_name"] for call in calls], ["skill-a", "skill-b"])
        self.assertIn("result-skill-a", calls[-1]["dependency_outputs"][0]["text"])
        self.assertIn("确认意见", calls[-1]["dependency_outputs"][0]["text"])
        self.assertEqual(calls[-1]["dependency_outputs"][0]["artifacts"][0]["id"], gate["artifacts"][0]["id"])
        self.assertTrue(all("skill_phases" not in call for call in calls))

    def test_acp_migration_rejects_old_waiting_and_queued_sessions(self):
        for resume_before_restart in (False, True):
            with self.subTest(resume_before_restart=resume_before_restart):
                workflow_id = store.create_workflow("legacy session", [
                    {"id": "collect", "name": "收集", "skill": "skill-a", "interactive": True},
                ])
                response = web_module.create_workflow_execution(workflow_id, web_module.CSRF)
                execution_id = int(urlsplit(response.headers["location"]).path.rsplit("/", 1)[-1])
                store.claim()
                task = store.claim_next_task(execution_id)
                store.pause_skill_interaction(execution_id, task["id"], "legacy-1", "question", 1)
                pending = json.loads(store.get_execution(execution_id)["pending_input_json"])
                if resume_before_restart:
                    store.reply_skill_interaction(execution_id, task["id"], pending["request_id"], "continue")
                store.recover_worker()
                self.assertEqual(store.get_execution(execution_id)["status"], "failed")
                self.assertIn("旧 CLI", store.get_execution(execution_id)["error"])
                self.assertEqual(next(run for run in store.get_task_runs(execution_id)
                                      if run["id"] == task["id"])["status"], "failed")

    def test_interactive_skill_multi_turn_keeps_task_and_artifacts(self):
        from starlette.requests import Request
        from orchestrator.adapters.agents.interaction import SkillTurn

        workflow_id = store.create_workflow("interactive", [
            {"id": "collect", "name": "收集", "skill": "skill-a", "interactive": True,
             "output_files": ["draft.md", "final.md", "收集 - 第 1 轮.md"]},
            {"id": "next", "skill": "skill-b", "depends_on": ["collect"]},
        ])
        response = web_module.create_workflow_execution(workflow_id, web_module.CSRF)
        execution_id = int(urlsplit(response.headers["location"]).path.rsplit("/", 1)[-1])
        created = store.get_execution(execution_id)
        self_dir = Path(created["workspace"])
        scratch = Path(created["scratch_path"])
        calls = []
        class FakeAdapter:
            def run(self, execution, on_output):
                self.assert_scratch(execution)
                calls.append(execution)
                if not execution["interactive"]:
                    return "downstream result"
                previous = execution["interaction"]
                turn = previous.get("turn", 0) + 1
                if turn == 1:
                    (scratch / "draft.md").write_text("source-only", encoding="utf-8")
                else:
                    assert (scratch / "draft.md").read_text(encoding="utf-8") == "source-only"
                if turn < 3:
                    (self_dir / "draft.md").write_text(f"draft {turn}", encoding="utf-8")
                    (self_dir / "收集 - 第 1 轮.md").write_text("temporary", encoding="utf-8")
                    return SkillTurn("awaiting_input", f"question {turn}", "session-123", protocol="acp")
                # A revert must use the old archived digest, not simply the highest artifact ID.
                (self_dir / "draft.md").write_text("draft 1", encoding="utf-8")
                (self_dir / "收集 - 第 1 轮.md").unlink()
                (self_dir / "final.md").write_text("final", encoding="utf-8")
                return SkillTurn("completed", "final result", "session-123", protocol="acp")

            def assert_scratch(self, execution):
                assert Path(execution["scratch_path"]) == scratch
                assert Path(execution["workspace"]) == self_dir
        with patch("orchestrator.worker.get_agent_adapter", return_value=FakeAdapter()):
            execute(store.claim())
            first = json.loads(store.get_execution(execution_id)["pending_input_json"])
            self.assertEqual(first["kind"], "skill_interaction")
            self.assertEqual(first["turn"], 1)
            self.assertEqual(len(first["artifacts"]), 3)
            task_id = first["task_run_id"]
            self.assertEqual(len(calls), 1)
            self.assertEqual(store.get_execution(execution_id)["status"], "awaiting_input")
            request = Request({"type": "http", "path": f"/executions/{execution_id}", "headers": []})
            overview = web_module.execution_detail(request, execution_id).body.decode("utf-8")
            self.assertIn("回复 Skill", overview)
            self.assertIn(first["request_id"], overview)
            self.assertIn("question 1", overview)
            turn_copy = f"{first['phase_name']} - 第 1 轮.md"
            turn_artifact = next(a for a in first["artifacts"] if a["id"] == first["turn_artifact_id"])
            turn_url = f"/executions/{execution_id}/artifacts/{turn_artifact['id']}"
            self.assertNotIn(turn_url, overview)
            self.assertIn(turn_copy, overview)  # The same-named business file remains visible.
            for name in ("draft.md", "收集 - 第 1 轮.md"):
                artifact = next(a for a in first["artifacts"] if a["name"] == name and a["id"] != turn_artifact["id"])
                artifact_url = f"/executions/{execution_id}/artifacts/{artifact['id']}"
                self.assertIn(name, overview)
                self.assertIn(f'href="{artifact_url}"', overview)
                self.assertIn(f'data-preview-url="/api{artifact_url}/preview"', overview)
            outputs = web_module.execution_detail(request, execution_id, tab="outputs").body.decode("utf-8")
            self.assertIn(turn_copy, outputs)
            self.assertIn(f'href="{turn_url}"', outputs)
            self.assertEqual(web_module.download_artifact(execution_id, turn_artifact["id"]).path.read_text(encoding="utf-8"), "question 1")
            flow = web_module.execution_detail(request, execution_id, tab="flow").body.decode("utf-8")
            self.assertNotIn('id="skill-response"', flow)
            with self.assertRaises(store.Conflict):
                store.resume_execution(execution_id, "approve", gate_task_run_id=task_id)
            with self.assertRaises(ValueError):
                store.reply_skill_interaction(execution_id, task_id, first["request_id"], " ")
            store.recover_worker()
            self.assertEqual(store.get_execution(execution_id)["status"], "awaiting_input")
            self.assertEqual(store.get_execution(execution_id)["scratch_path"], str(scratch))
            self.assertEqual((scratch / "draft.md").read_text(encoding="utf-8"), "source-only")
            response = web_module.reply_skill(execution_id, web_module.CSRF, task_id, first["request_id"], "修改")
            self.assertEqual(response.status_code, 303)
            with self.assertRaises(store.Conflict):
                store.reply_skill_interaction(execution_id, task_id, first["request_id"], "duplicate")
            execute(store.claim())
            second = json.loads(store.get_execution(execution_id)["pending_input_json"])
            self.assertEqual(second["task_run_id"], task_id)
            self.assertEqual(second["turn"], 2)
            self.assertNotEqual(first["request_id"], second["request_id"])
            self.assertEqual(len(second["artifacts"]), 3)
            self.assertEqual(len(store.get_artifacts(execution_id)), 5)
            second_copy = f"{second['phase_name']} - 第 2 轮.md"
            second_overview = web_module.execution_detail(request, execution_id).body.decode("utf-8")
            self.assertIn("question 2", second_overview)
            revised_draft = next(a for a in second["artifacts"] if a["name"] == "draft.md")
            self.assertIn("draft.md", second_overview)
            self.assertIn(f'data-preview-url="/api/executions/{execution_id}/artifacts/{revised_draft["id"]}/preview"', second_overview)
            self.assertNotIn(second_copy, second_overview)
            outputs = web_module.execution_detail(request, execution_id, tab="outputs").body.decode("utf-8")
            self.assertIn(turn_copy, outputs)
            self.assertIn(second_copy, outputs)
            with self.assertRaises(store.Conflict):
                store.reply_skill_interaction(execution_id, task_id, first["request_id"], "stale")
            store.reply_skill_interaction(execution_id, task_id, second["request_id"], "确认")
            execute(store.claim())
        self.assertEqual(store.get_execution(execution_id)["status"], "succeeded")
        self.assertEqual([item["task_run_id"] for item in calls[:3]], [task_id] * 3)
        self.assertEqual(calls[1]["interaction"]["reply"], "修改")
        self.assertEqual(calls[2]["interaction"]["reply"], "确认")
        self.assertEqual(calls[2]["interaction"]["session_id"], "session-123")
        self.assertEqual(calls[3]["dependency_outputs"][0]["text"], "final result")
        transferred = calls[3]["dependency_outputs"][0]["artifacts"]
        self.assertEqual(len(transferred), 3)
        self.assertIn("final.md", [a["name"] for a in transferred])
        self.assertNotIn("收集 - 第 1 轮.md", [a["name"] for a in transferred])
        drafts = [a for a in transferred if a["name"] == "draft.md"]
        self.assertEqual(len(drafts), 1)
        self.assertEqual(Path(drafts[0]["path"]).read_text(encoding="utf-8"), "draft 1")
        historical = [a for a in store.get_artifacts(execution_id) if a["name"] == "draft.md"]
        self.assertEqual(len(historical), 2)
        task = next(row for row in store.get_task_runs(execution_id) if row["id"] == task_id)
        interaction = json.loads(task["output_json"])["interaction"]
        self.assertEqual(interaction["session_id"], "session-123")
        self.assertEqual(interaction["turn"], 3)
        self.assertGreaterEqual(interaction["active_seconds"], 0)
        self.assertEqual(task["attempt"], 1)
        self.assertTrue(scratch.exists())
        self.assertNotIn("source-only", [Path(a["path"]).read_text(encoding="utf-8") for a in historical])
        store.delete_execution(execution_id)
        self.assertFalse(scratch.exists())
        self.assertFalse(self_dir.exists())

    def test_interactive_skill_failure_preserves_declared_files(self):
        from orchestrator.adapters.agents.interaction import parse_turn

        workflow_id = store.create_workflow("interactive error", [
            {"id": "collect", "skill": "skill-a", "interactive": True, "output_files": ["draft.md"]},
            {"id": "next", "skill": "skill-b", "depends_on": ["collect"]},
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(self.data_dir))
        class FakeAdapter:
            def run(self, execution, on_output):
                (Path(execution["workspace"]) / "draft.md").write_text("recover me", encoding="utf-8")
                return parse_turn('{"metadata":{"status":"completed","message":"example"}', "session-1")
        with patch("orchestrator.worker.get_agent_adapter", return_value=FakeAdapter()):
            with patch("orchestrator.worker.time.monotonic", side_effect=[10, 15]):
                execute(store.claim())
        execution = store.get_execution(execution_id)
        self.assertEqual(execution["status"], "failed")
        self.assertIn("unclosed JSON", execution["error"])
        collect, downstream = [row for row in store.get_task_runs(execution_id) if row["task_type"] == "workflow_task"]
        self.assertEqual(json.loads(collect["output_json"])["interaction"]["active_seconds"], 5)
        self.assertIsNone(downstream["started_at"])
        artifacts = store.get_artifacts(execution_id)
        self.assertEqual([a["name"] for a in artifacts], ["draft.md"])
        self.assertEqual(Path(artifacts[0]["path"]).read_text(encoding="utf-8"), "recover me")

    def test_interactive_skill_waiting_can_be_cancelled(self):
        workflow_id = store.create_workflow("interactive cancellation", [
            {"id": "collect", "skill": "skill-a", "interactive": True},
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(self.data_dir))
        store.claim()
        task = store.claim_next_task(execution_id)
        for event in ("step_started", "step_completed", "step_started"):
            store.record_agent_event(execution_id, {"event": event, "task_run_id": task["id"], "step_id": "edit"})
        store.pause_skill_interaction(execution_id, task["id"], "session-1", "question", 1)
        pending = json.loads(store.get_execution(execution_id)["pending_input_json"])
        self.assertEqual(store.request_cancel_execution(execution_id), "cancelled")
        steps = [row for row in store.get_task_runs(execution_id) if row["task_type"] == "agent_step"]
        self.assertEqual([step["status"] for step in steps], ["succeeded", "cancelled"])
        with self.assertRaises(store.Conflict):
            store.reply_skill_interaction(execution_id, task["id"], pending["request_id"], "continue")
        self.assertIsNone(store.claim())

    def test_execution_tabs_keep_header_and_approval_only_in_overview(self):
        from starlette.requests import Request

        workflow_id = store.create_workflow("tab-approval", [
            {"id": "collect", "skill": "skill-a", "prompt": "Collect"},
            {"id": "review", "type": "approval", "depends_on": ["collect"]},
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(self.data_dir))
        request = Request({"type": "http", "path": f"/executions/{execution_id}", "headers": []})

        def assert_tabs(waiting):
            for tab, expected in (
                ("overview", 'id="overview-summary"'),
                ("flow", 'id="flow-timeline"'),
                ("logs", 'id="stage-logs"'),
                ("outputs", 'id="artifact-list"'),
            ):
                with self.subTest(tab=tab, waiting=waiting):
                    html = web_module.execution_detail(request, execution_id, tab=tab).body.decode("utf-8")
                    self.assertIn(expected, html)
                    if tab == "overview":
                        self.assertIn('id="execution-title"', html)
                        self.assertNotIn('id="overview-approval-hint"', html)
                        if waiting:
                            self.assertIn('id="confirmation-form"', html)
                        else:
                            self.assertNotIn('id="confirmation-form"', html)
                    else:
                        self.assertNotIn('id="execution-title"', html)
                        self.assertNotIn('id="confirmation-form"', html)
                        self.assertNotIn('class="surface panel approval-panel"', html)
                        self.assertIn('id="overview-approval-hint"' + (">" if waiting else " hidden>"), html)

        assert_tabs(False)
        store.claim()
        upstream = store.claim_next_task(execution_id)
        store.complete_task_run(execution_id, upstream["id"], "draft")
        gate = store.claim_next_task(execution_id)
        store.pause_approval(execution_id, gate["id"])
        assert_tabs(True)

    def test_approval_revision_creates_new_attempt_and_keeps_history(self):
        workflow = store.create_workflow("revision", [
            {"id": "collect", "type": "skill", "skill": "skill-a", "prompt": "Collect"},
            {"id": "review", "type": "approval", "depends_on": ["collect"]},
        ])
        execution_id = store.create_workflow_execution(workflow, str(self.data_dir))
        calls = []
        class FakeAdapter:
            def run(self, execution, on_output):
                calls.append(execution)
                return "result"
        with patch("orchestrator.worker.get_agent_adapter", return_value=FakeAdapter()):
            execute(store.claim())
            gate = json.loads(store.get_execution(execution_id)["pending_input_json"])
            store.resume_execution(execution_id, "revise", "补充接口", gate_task_run_id=gate["task_run_id"])
            execute(store.claim())
            self.assertEqual(store.get_execution(execution_id)["status"], "awaiting_input")
            self.assertIn("补充接口", calls[-1]["revision_feedback"])
            new_gate = json.loads(store.get_execution(execution_id)["pending_input_json"])
            with self.assertRaises(store.Conflict):
                store.resume_execution(execution_id, "approve", gate_task_run_id=gate["task_run_id"])
            self.assertEqual(store.get_execution(execution_id)["status"], "awaiting_input")
            self.assertTrue(calls[-1]["revision_artifacts"])
            store.resume_execution(execution_id, "approve", gate_task_run_id=new_gate["task_run_id"])
            execute(store.claim())
        self.assertEqual(store.get_execution(execution_id)["status"], "succeeded")
        self.assertEqual(len(calls), 2)
        artifacts = [row for row in store.get_artifacts(execution_id) if row["task_type"] == "workflow_task"]
        self.assertEqual({row["attempt"] for row in artifacts}, {1, 2})

    def test_revision_feedback_survives_failed_task_retry(self):
        workflow = store.create_workflow("retry-revision", [
            {"id": "collect", "skill": "skill-a", "interactive": True},
            {"id": "review", "type": "approval", "depends_on": ["collect"]},
        ])
        execution_id = store.create_workflow_execution(workflow, str(self.data_dir))
        store.claim()
        first = store.claim_next_task(execution_id)
        store.add_artifact(execution_id, first["id"], "draft.md", self.data_dir / "draft.md", "text/markdown", 0)
        store.complete_task_run(execution_id, first["id"], "draft")
        gate = store.claim_next_task(execution_id)
        with self.assertRaises(store.Conflict):
            store.complete_task_run(execution_id, gate["id"], "bypass")
        store.pause_approval(execution_id, gate["id"])
        store.resume_execution(execution_id, "revise", "fix interface", gate_task_run_id=gate["id"])
        store.claim()
        revised = store.claim_next_task(execution_id)
        store.pause_skill_interaction(execution_id, revised["id"], "session-1", "continue?", 1)
        pending = json.loads(store.get_execution(execution_id)["pending_input_json"])
        store.reply_skill_interaction(execution_id, revised["id"], pending["request_id"], "yes")
        store.claim()
        store.claim_next_task(execution_id)
        store.fail_task_run(execution_id, revised["id"], "temporary error")
        store.retry_task_run(execution_id, revised["id"])
        store.claim()
        retried = store.claim_next_task(execution_id)
        self.assertEqual(retried["definition"]["revision_artifacts"][0]["name"], "draft.md")
        self.assertIn("fix interface", retried["definition"]["revision_feedback"])

    def test_cancel_waiting_approval_does_not_start_downstream(self):
        workflow = store.create_workflow("cancel-approval", [
            {"id": "collect", "skill": "skill-a", "prompt": "Collect"},
            {"id": "review", "type": "approval", "depends_on": ["collect"]},
            {"id": "write", "skill": "skill-b", "prompt": "Write", "depends_on": ["review"]},
        ])
        execution_id = store.create_workflow_execution(workflow, str(self.data_dir))
        store.claim()
        first = store.claim_next_task(execution_id)
        store.complete_task_run(execution_id, first["id"], "draft")
        gate = store.claim_next_task(execution_id)
        store.pause_approval(execution_id, gate["id"])
        self.assertEqual(store.request_cancel_execution(execution_id), "cancelled")
        with self.assertRaises(store.Conflict):
            store.resume_execution(execution_id, "approve", gate_task_run_id=gate["id"])
        self.assertIsNone(store.claim())
        rows = [row for row in store.get_task_runs(execution_id) if row["task_type"] == "workflow_task"]
        self.assertEqual([row["status"] for row in rows], ["succeeded", "cancelled", "cancelled"])

    def test_all_dependencies_keep_artifact_references_when_text_is_long(self):
        prompt = TraeAdapter._build_prompt({
            "skill_name": "skill-a", "prompt": "Run",
            "dependency_outputs": [
                {"name": "Long", "task_id": "a", "text": "x" * 40000},
                {"name": "Next", "task_id": "b", "text": "important",
                 "artifacts": [{"name": "report.md", "path": "/archive/report.md"}]},
            ],
        }, "helper")
        self.assertIn("important", prompt)
        self.assertIn("/archive/report.md", prompt)
        self.assertIn("上游输出已截断", prompt)

    def test_approval_requires_skill_dependency(self):
        with self.assertRaises(ValueError):
            store.validate_workflow_tasks([{"id": "review", "type": "approval", "depends_on": []}])
        tasks = store.validate_workflow_tasks([
            {"id": "collect", "skill": "skill-a", "prompt": "Collect"},
            {"id": "review", "type": "approval", "depends_on": ["collect"]},
        ])
        self.assertEqual(tasks[0]["type"], "skill")

    def test_single_skill_ignores_internal_phase_declarations(self):
        skill = self.data_dir / ".trae" / "skills" / "code-review" / "SKILL.md"
        skill.write_text("# Example\n\n## 阶段一：分析\n等待用户确认\n", encoding="utf-8")
        execution_id = self.create_single_task_execution("code-review", "Run", str(self.data_dir))
        calls = []
        class FakeAdapter:
            def run(self, execution, on_output):
                calls.append(execution)
                return "x" * 5000
        with patch("orchestrator.worker.get_agent_adapter", return_value=FakeAdapter()):
            execute(store.claim())
        self.assertEqual(store.get_execution(execution_id)["status"], "succeeded")
        self.assertEqual(len(calls), 1)
        self.assertFalse(any(row["task_type"] == "skill_phase" for row in store.get_task_runs(execution_id)))

    def test_agent_cannot_trigger_an_approval_with_phase_event(self):
        execution, task = self.create_and_claim()
        with self.assertRaises(ValueError):
            store.record_agent_event(execution["id"], {"event": "phase_completed", "task_run_id": task["id"], "phase_id": "gate"})
        self.assertEqual(store.get_execution(execution["id"])["status"], "running")

    def test_visual_builder_definition_uses_existing_create_and_run_contract(self):
        skills = web_module.skills_for_workspace()
        self.assertIn("skill-a", skills["skills"])
        tasks = [
            {"id": "task-1", "type": "skill", "name": "Collect", "skill": "skill-a",
             "prompt": "Collect", "depends_on": []},
            {"id": "task-2", "type": "approval", "name": "Review",
             "depends_on": ["task-1"], "message": "Review result"},
            {"id": "task-3", "type": "skill", "name": "Write", "skill": "skill-b",
             "prompt": "Write", "depends_on": ["task-2"], "timeout_seconds": 60},
        ]
        response = web_module.create_workflow(web_module.CSRF, "Visual workflow", json.dumps(tasks))
        self.assertEqual(response.status_code, 303)
        workflow = next(row for row in store.list_workflows() if row["name"] == "Visual workflow")
        saved = json.loads(store.get_workflow(workflow["id"])["definition_json"])["tasks"]
        self.assertEqual(saved, store.validate_workflow_tasks(tasks))
        self.assertNotIn("source_workspace", json.loads(workflow["definition_json"]))
        launch = web_module.create_workflow_execution(workflow["id"], web_module.CSRF)
        self.assertEqual(launch.status_code, 303)
        self.assertTrue(launch.headers["location"].endswith("?tab=flow"))

    def test_legacy_shortcut_history_preserved_but_not_runnable_definition(self):
        from fastapi import HTTPException
        workflow_id = store.create_workflow("legacy shortcut", [
            {"id": "run", "skill": "code-review", "prompt": "Old run"},
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(self.data_dir))
        with store.connection(write=True) as db:
            db.execute("UPDATE workflows SET agent='trae' WHERE id=?", (workflow_id,))
            db.execute("UPDATE executions SET agent='trae' WHERE id=?", (execution_id,))
        self.assertEqual(store.list_workflows(), [])
        self.assertEqual(store.get_execution(execution_id)["status"], "queued")
        self.assertEqual(len(store.list_executions()), 1)
        with self.assertRaises(HTTPException) as error:
            web_module.create_workflow_execution(workflow_id, web_module.CSRF)
        self.assertEqual(error.exception.status_code, 404)
        self.assertEqual(len(store.get_task_runs(execution_id)), 2)

    def test_launches_get_independent_directories_under_configured_root(self):
        workflow_id = store.create_workflow("Runs", [
            {"id": "run", "skill": "code-review", "prompt": "Run"},
        ])
        config = self.data_dir / "kestra-lite.toml"
        config.write_text('[workspace]\nroot = "custom root"\n', encoding="utf-8")
        directories = []
        with patch.object(Path, "cwd", return_value=self.data_dir):
            for _ in range(2):
                result = web_module.create_workflow_execution(workflow_id, web_module.CSRF)
                execution_id = int(urlsplit(result.headers["location"]).path.rsplit("/", 1)[-1])
                run = store.get_execution(execution_id)
                path = Path(run["workspace"])
                self.assertEqual(path.parent, self.data_dir.resolve() / "custom root")
                self.assertTrue(run["managed_workspace"])
                self.assertEqual(list(path.iterdir()), [])
                directories.append(path)
            self.assertNotEqual(*directories)
            config.unlink()
            store.request_cancel_execution(execution_id)
            store.delete_execution(execution_id)
            self.assertTrue(directories[0].is_dir())
            self.assertFalse(directories[1].exists())

    def test_web_assets_and_workflow_routes_exist(self):
        self.assertTrue((UI_DIR / "templates" / "index.html").is_file())
        self.assertTrue((UI_DIR / "templates" / "detail.html").is_file())
        detail_template = (UI_DIR / "templates" / "execution_flow.html").read_text(encoding="utf-8")
        self.assertIn("task-retry-form", detail_template)
        self.assertIn("复用历史结果", detail_template)
        self.assertTrue((UI_DIR / "templates" / "workflows.html").is_file())
        paths = {route.path for route in app.routes}
        expected = {
            "/", "/workflows", "/executions/{execution_id}",
            "/workflows/{workflow_id}/executions",
            "/api/executions/{execution_id}/events",
            "/api/executions/{execution_id}/snapshot",
            "/executions/{execution_id}/confirm",
            "/executions/{execution_id}/retry",
            "/executions/{execution_id}/cancel",
            "/executions/{execution_id}/tasks/{task_run_id}/retry",
        }
        self.assertTrue(expected.issubset(paths))
        self.assertNotIn("/executions", paths)


if __name__ == "__main__":
    unittest.main()
