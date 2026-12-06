from pathlib import Path
from urllib.parse import unquote, urlsplit
import json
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

from starlette.requests import Request
from unittest.mock import patch

from orchestrator import output_files, skill_review
from orchestrator.adapters.agents.base import AgentExecutionCancelled
from orchestrator.adapters.agents.interaction import SkillTurn
from orchestrator.adapters.agents.prompt import _build_prompt
from orchestrator.adapters.agents.acp_launch import resolve_permission_mode, build_acp_command
from orchestrator.api.web import UI_DIR, app
from orchestrator.api import web as web_module
from orchestrator.api.execution_view import _duration_text, beijing_time, execution_overview, flow_view
from orchestrator.storage import store
from orchestrator.worker import _materialize_inputs, _verify_materialized_inputs, execute, main as worker_main
from orchestrator.skills import resolve_skill
from orchestrator.skill_snapshots import create_skill_snapshot


def _path_is_within(path, parent):
    path = os.path.normcase(os.path.abspath(path))
    parent = os.path.normcase(os.path.abspath(parent))
    try:
        return os.path.commonpath((path, parent)) == parent
    except ValueError:
        return False


def completed_turn(message, session_id="test-session"):
    """Return the structured result required by the multi-turn Skill Task contract."""
    return SkillTurn("completed", message, session_id, protocol="acp")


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


    def write_skill_contract(self, skill_name, *, inputs=None, outputs=None):
        lines = ["---", f"name: {skill_name}", "metadata:", "  kestra_lite:"]
        if inputs:
            lines.append("    inputs:")
            for item in inputs:
                lines.append(f"      - name: {item['name']}")
                lines.append(f"        required: {'true' if item.get('required', True) else 'false'}")
        if outputs:
            lines.append("    outputs:")
            for item in outputs:
                lines.append(f"      - name: {item['name']}")
                lines.append(f"        path: {item['path']}")
        lines.extend(["---", f"# {skill_name}", ""])
        path = self.data_dir / ".trae" / "skills" / skill_name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines), encoding="utf-8")
        return path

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

    def create_agent_execution(self, workspace=None, skills=None):
        skills = skills or ["skill-a", "skill-b", "skill-c"]
        workflow_id = store.create_workflow("agent-skill-poc", [{
            "id": "agent",
            "type": "agent",
            "name": "自主 Skill 编排",
            "agent": "trae",
            "skills": skills,
            "prompt": "依次调用需要的 Skill 并生成最终报告。",
            "output_files": ["poc/*.md"],
        }])
        execution_id = store.create_workflow_execution(
            workflow_id, str(workspace or self.data_dir)
        )
        execution = store.claim()
        self.assertEqual(execution["id"], execution_id)
        return execution

    def prepare_agent_task_snapshot(self, execution, task):
        skills = [resolve_skill(name) for name in task["definition"]["skills"]]
        snapshot = create_skill_snapshot(
            execution["workspace"], task["definition"]["id"], skills
        )
        store.set_task_skill_snapshot(execution["id"], task["id"], snapshot)
        return {item["name"]: item for item in snapshot["skills"]}

    def test_agent_task_validates_selected_skill_allowlist(self):
        normalized = store.validate_workflow_tasks([{
            "id": "agent",
            "type": "agent",
            "name": "Agent",
            "skills": ["skill-a", "skill-b"],
            "prompt": "Produce a report.",
            "output_files": ["reports/*.md"],
        }])
        self.assertEqual(normalized[0]["type"], "agent")
        self.assertEqual(normalized[0]["skills"], ["skill-a", "skill-b"])
        self.assertTrue(normalized[0]["interactive"])
        with self.assertRaisesRegex(ValueError, "任务目标 Prompt"):
            store.validate_workflow_tasks([{
                "id": "agent", "type": "agent", "skills": ["skill-a"], "prompt": "  ",
            }])
        for skills in ([], ["skill-a", "skill-a"], ["../outside"], ["skill-a"] * 11):
            with self.subTest(skills=skills), self.assertRaises(ValueError):
                store.validate_workflow_tasks([{
                    "id": "agent", "type": "agent", "skills": skills, "prompt": "Run",
                }])


    def test_agent_io_contracts_bind_across_skill_and_agent_tasks(self):
        tasks = [
            {
                "id": "skill-source",
                "skill": "skill-a",
                "skill_outputs": [{"name": "source", "path": "reports/source.md"}],
            },
            {
                "id": "agent-analysis",
                "type": "agent",
                "skills": ["skill-b"],
                "prompt": "Analyze the source.",
                "inputs": [{"name": "source", "required": True}],
                "outputs": [{"name": "analysis", "path": "reports/analysis.md"}],
                "depends_on": ["skill-source"],
            },
            {
                "id": "agent-report",
                "type": "agent",
                "skills": ["skill-c"],
                "prompt": "Write a report.",
                "inputs": [{"name": "analysis", "required": True}],
                "depends_on": ["agent-analysis"],
            },
            {
                "id": "skill-report",
                "skill": "skill-document",
                "skill_inputs": [{"name": "analysis", "required": True}],
                "depends_on": ["agent-analysis"],
            },
        ]
        normalized = store.validate_workflow_tasks(tasks)
        by_id = {task["id"]: task for task in normalized}
        self.assertEqual(by_id["agent-analysis"]["input_bindings"], [
            {"input": "source", "from_task": "skill-source", "output": "source"},
        ])
        self.assertEqual(by_id["agent-report"]["input_bindings"], [
            {"input": "analysis", "from_task": "agent-analysis", "output": "analysis"},
        ])
        self.assertEqual(by_id["skill-report"]["input_bindings"], [
            {"input": "analysis", "from_task": "agent-analysis", "output": "analysis"},
        ])

    def test_approval_proxies_named_outputs_from_an_agent_task(self):
        tasks = [
            {
                "id": "agent",
                "type": "agent",
                "skills": ["skill-a"],
                "prompt": "Analyze.",
                "outputs": [{"name": "analysis", "path": "reports/analysis.md"}],
            },
            {"id": "review", "type": "approval", "depends_on": ["agent"]},
            {
                "id": "report",
                "skill": "skill-document",
                "skill_inputs": [{"name": "analysis", "required": True}],
                "depends_on": ["review"],
            },
        ]
        normalized = store.validate_workflow_tasks(tasks)
        report = next(task for task in normalized if task["id"] == "report")
        self.assertEqual(report["input_bindings"], [
            {"input": "analysis", "from_task": "review", "output": "analysis"},
        ])

    def test_agent_io_contract_rejects_invalid_names_paths_and_skill_schema_overrides(self):
        invalid = [
            [{
                "id": "agent", "type": "agent", "skills": ["skill-a"], "prompt": "Run",
                "inputs": [{"name": "NUL", "required": True}],
            }],
            [{
                "id": "agent", "type": "agent", "skills": ["skill-a"], "prompt": "Run",
                "outputs": [{"name": "result", "path": "../outside.md"}],
            }],
            [{
                "id": "agent", "type": "agent", "skills": ["skill-a"], "prompt": "Run",
                "outputs": [
                    {"name": "first", "path": "reports"},
                    {"name": "second", "path": "reports/result.md"},
                ],
            }],
            [{
                "id": "skill", "skill": "skill-a", "inputs": [{"name": "source"}],
            }],
        ]
        for tasks in invalid:
            with self.subTest(tasks=tasks), self.assertRaises(ValueError):
                store.validate_workflow_tasks(tasks)

    def test_agent_skill_invocations_are_persisted_and_visible(self):
        execution = self.create_agent_execution()
        task = store.claim_next_task(execution["id"])
        self.assertEqual(task["definition"]["type"], "agent")
        skill_snapshots = self.prepare_agent_task_snapshot(execution, task)
        call_ids = []
        for call_id, skill_name in (
            ("survey", "skill-a"), ("architecture", "skill-b"), ("report", "skill-c"),
        ):
            call_id_value = store.record_agent_event(execution["id"], {
                "event": "skill_started", "task_run_id": task["id"],
                "step_id": call_id, "name": skill_name,
                "input": {
                    "description": skill_snapshots[skill_name]["description"],
                    "sha256": skill_snapshots[skill_name]["sha256"],
                    "tree_sha256": skill_snapshots[skill_name]["tree_sha256"],
                },
            })
            call_ids.append(call_id_value)
            store.record_agent_event(execution["id"], {
                "event": "skill_completed", "task_run_id": task["id"],
                "step_id": call_id, "output": {"text": f"{skill_name} completed"},
            })
        runs = store.get_task_runs(execution["id"])
        calls = [run for run in runs if run["task_type"] == "skill_call"]
        self.assertEqual(len(calls), 3)
        self.assertEqual([run["status"] for run in calls], ["succeeded"] * 3)
        self.assertEqual([run["parent_id"] for run in calls], [task["id"]] * 3)
        self.assertEqual([run["name"] for run in calls], [
            "Skill · skill-a", "Skill · skill-b", "Skill · skill-c",
        ])
        overview = execution_overview(store.get_execution(execution["id"]), runs)
        self.assertEqual(overview["kind"], "Skill 调用")
        self.assertEqual((overview["completed"], overview["total"]), (3, 3))
        store.complete_task_run(execution["id"], task["id"], "Agent report complete.")
        store.complete_execution(execution["id"], execution["root_task_run_id"], "Agent report complete.")
        request = Request({"type": "http", "path": f"/executions/{execution['id']}", "headers": []})
        flow_html = web_module.execution_detail(request, execution["id"], tab="flow").body.decode("utf-8")
        self.assertEqual(flow_html.count('<span class="flow-node-kind">Skill 调用</span>'), 3)
        self.assertIn("自主 Skill 编排", flow_html)

    def test_agent_task_cannot_invoke_a_skill_outside_its_allowlist(self):
        execution = self.create_agent_execution(skills=["skill-a"])
        task = store.claim_next_task(execution["id"])
        with self.assertRaisesRegex(ValueError, "not in this Agent Task"):
            store.record_agent_event(execution["id"], {
                "event": "skill_started", "task_run_id": task["id"],
                "step_id": "outside", "name": "skill-b",
            })

    def test_skill_invocation_events_are_rejected_for_regular_skill_tasks(self):
        execution, task = self.create_and_claim()
        with self.assertRaisesRegex(store.Conflict, "only accepted from an Agent Task"):
            store.record_agent_event(execution["id"], {
                "event": "skill_started", "task_run_id": task["id"],
                "step_id": "not-agent", "name": "skill-a",
            })

    def test_agent_task_worker_resolves_allowlist_and_archives_declared_files(self):
        execution = self.create_agent_execution()
        seen = {}

        class FakeAdapter:
            def run(self, task_execution, on_output):
                seen.update(task_execution)
                output = Path(task_execution["workspace"]) / "poc" / "agent-result.md"
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_text("# Agent result\\n", encoding="utf-8")
                return completed_turn("Three Skills completed.")

        with patch("orchestrator.worker.get_agent_adapter", return_value=FakeAdapter()):
            execute(execution)

        self.assertEqual(seen["task_type"], "agent")
        self.assertEqual([item["name"] for item in seen["allowed_skills"]], [
            "skill-a", "skill-b", "skill-c",
        ])
        snapshot_root = Path(seen["skill_snapshot"]["root"])
        snapshot_base = (Path(seen["workspace"]) / ".kestra" / "skill-snapshots").resolve()
        self.assertEqual(os.path.normcase(str(snapshot_root.parent.resolve())), os.path.normcase(str(snapshot_base)))
        self.assertTrue(all(
            Path(item["path"]).is_file()
            and _path_is_within(item["path"], snapshot_root)
            and (Path(item["directory"]) / "SKILL.md").is_file()
            for item in seen["allowed_skills"]
        ))
        with store.connection() as db:
            persisted = db.execute(
                "SELECT input_json FROM task_runs WHERE id = ?",
                (seen["task_run_id"],),
            ).fetchone()
        self.assertEqual(
            json.loads(persisted["input_json"])["skill_snapshot"],
            seen["skill_snapshot"],
        )
        # Internal snapshot paths must not leak into browser/API Task Run payloads.
        public_task = next(
            row for row in store.get_task_runs(execution["id"])
            if row["task_type"] == "workflow_task"
        )
        self.assertNotIn("skill_snapshot", json.loads(public_task["input_json"]))
        artifacts = store.get_artifacts(execution["id"])
        self.assertTrue(any(Path(item["name"]).name == "agent-result.md" for item in artifacts))
        self.assertEqual(store.get_execution(execution["id"])["status"], "succeeded")

    def test_agent_task_can_pause_and_resume_acp_interaction(self):
        execution = self.create_agent_execution(skills=["skill-a"])
        task = store.claim_next_task(execution["id"])
        skill_snapshot = self.prepare_agent_task_snapshot(execution, task)
        store.pause_skill_interaction(
            execution["id"], task["id"], "agent-session", "需要用户确认后继续。",
            1, protocol="acp",
        )
        waiting = store.get_execution(execution["id"])
        pending = json.loads(waiting["pending_input_json"])
        self.assertEqual(waiting["status"], "awaiting_input")
        self.assertEqual(pending["kind"], "skill_interaction")
        self.assertEqual(pending["task_type"], "agent")
        self.assertEqual(pending["task_run_id"], task["id"])

        store.reply_skill_interaction(
            execution["id"], task["id"], pending["request_id"], "确认，继续。"
        )
        self.assertEqual(store.get_execution(execution["id"])["status"], "queued")
        resumed = store.claim()
        self.assertEqual(resumed["id"], execution["id"])
        resumed_task = store.claim_next_task(execution["id"])
        self.assertEqual(resumed_task["id"], task["id"])
        self.assertEqual(resumed_task["definition"]["interaction"]["session_id"], "agent-session")
        self.assertEqual(resumed_task["definition"]["interaction"]["reply"], "确认，继续。")
        self.assertEqual(resumed_task["definition"]["skill_snapshot"]["skills"][0]["tree_sha256"],
                         skill_snapshot["skill-a"]["tree_sha256"])

    def test_fail_execution_closes_retried_skill_calls(self):
        execution = self.create_agent_execution(skills=["skill-a"])
        task = store.claim_next_task(execution["id"])
        skill_snapshot = self.prepare_agent_task_snapshot(execution, task)["skill-a"]
        event = {
            "event": "skill_started",
            "task_run_id": task["id"],
            "step_id": "reused-call-id",
            "name": "skill-a",
            "input": {
                "description": skill_snapshot["description"],
                "sha256": skill_snapshot["sha256"],
                "tree_sha256": skill_snapshot["tree_sha256"],
            },
        }
        store.record_agent_event(execution["id"], event)
        store.record_agent_event(execution["id"], {
            "event": "skill_completed",
            "task_run_id": task["id"],
            "step_id": "reused-call-id",
            "output": {"text": "first attempt"},
        })
        store.record_agent_event(execution["id"], event)
        store.fail_execution(
            execution["id"], execution["root_task_run_id"], "Unexpected scheduler failure."
        )
        calls = [
            row for row in store.get_task_runs(execution["id"])
            if row["task_type"] == "skill_call"
        ]
        self.assertEqual([row["attempt"] for row in calls], [1, 2])
        self.assertEqual([row["status"] for row in calls], ["succeeded", "failed"])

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
                return completed_turn(execution["prompt"])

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

    def test_agent_task_rejects_missing_skill_on_save_and_execution(self):
        from fastapi import HTTPException
        from orchestrator.skills import SkillNotFound

        tasks = [{
            "id": "agent",
            "type": "agent",
            "skills": ["missing-skill"],
            "prompt": "Run the selected Skill.",
        }]
        with patch(
            "orchestrator.api.web.resolve_skill",
            side_effect=SkillNotFound("Skill was not found."),
        ):
            with self.assertRaises(HTTPException) as save_error:
                web_module._save_workflow("Missing Agent Skill", json.dumps(tasks))
        self.assertEqual(save_error.exception.status_code, 422)

        workflow_id = store.create_workflow("Missing Agent Skill", tasks)
        with patch(
            "orchestrator.api.web.resolve_skill",
            side_effect=SkillNotFound("Skill was not found."),
        ):
            with self.assertRaises(HTTPException) as launch_error:
                web_module.create_workflow_execution(workflow_id, web_module.CSRF)
        self.assertEqual(launch_error.exception.status_code, 422)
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
            db.execute("ALTER TABLE task_runs DROP COLUMN resolved_inputs_json")

        store.initialize()

        with store.connection() as db:
            columns = {
                row["name"] for row in db.execute("PRAGMA table_info(task_runs)")
            }
        self.assertIn("reused_from_task_run_id", columns)
        self.assertIn("resolved_inputs_json", columns)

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
                return completed_turn(f"output:{task_execution['skill_name']}")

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



    def test_platform_input_directory_is_reserved_from_declared_output_patterns(self):
        with self.assertRaisesRegex(ValueError, "工作区相对路径"):
            output_files.validate_patterns([".kestra/inputs/*.json"])

    def test_skill_contracts_auto_bind_and_reject_ambiguous_sources(self):
        producer_a = {
            "id": "source-a", "skill": "skill-a",
            "skill_outputs": [{"name": "findings", "path": "a/findings.json"}],
        }
        producer_b = {
            "id": "source-b", "skill": "skill-b",
            "skill_outputs": [{"name": "findings", "path": "b/findings.json"}],
        }
        consumer = {
            "id": "report", "skill": "skill-document",
            "skill_inputs": [{"name": "findings", "required": True}],
            "depends_on": ["source-a"],
        }
        normalized = store.validate_workflow_tasks([producer_a, consumer])
        self.assertEqual(
            normalized[1]["input_bindings"],
            [{"input": "findings", "from_task": "source-a", "output": "findings"}],
        )
        consumer["depends_on"] = ["source-a", "source-b"]
        with self.assertRaisesRegex(ValueError, "存在多个候选"):
            store.validate_workflow_tasks([producer_a, producer_b, consumer])
        consumer["input_bindings"] = [
            {"input": "findings", "from_task": "source-b", "output": "findings"}
        ]
        normalized = store.validate_workflow_tasks([producer_a, producer_b, consumer])
        self.assertEqual(normalized[2]["input_bindings"][0]["from_task"], "source-b")


    def test_skill_input_can_bind_multiple_upstream_artifacts(self):
        producer_a = {
            "id": "source-a", "skill": "skill-a",
            "skill_outputs": [{"name": "findings", "path": "a/findings.json"}],
        }
        producer_b = {
            "id": "source-b", "skill": "skill-b",
            "skill_outputs": [{"name": "findings", "path": "b/findings.json"}],
        }
        consumer = {
            "id": "report", "skill": "skill-document",
            "skill_inputs": [{"name": "findings", "required": False}],
            "depends_on": ["source-a", "source-b"],
            "input_bindings": [
                {"input": "findings", "from_task": "source-a", "output": "findings"},
                {"input": "findings", "from_task": "source-b", "output": "findings"},
            ],
        }
        normalized = store.validate_workflow_tasks([producer_a, producer_b, consumer])
        self.assertEqual(len(normalized[2]["input_bindings"]), 2)
        self.assertEqual(
            [item["from_task"] for item in normalized[2]["input_bindings"]],
            ["source-a", "source-b"],
        )

    def test_skill_input_can_select_multiple_different_outputs_from_one_upstream(self):
        producer = {
            "id": "source", "skill": "skill-a",
            "skill_outputs": [
                {"name": "findings", "path": "findings.csv"},
                {"name": "summary", "path": "summary.json"},
                {"name": "attachments", "path": "attachments.zip"},
            ],
        }
        consumer = {
            "id": "report", "skill": "skill-document",
            "skill_inputs": [{"name": "context", "required": False}],
            "depends_on": ["source"],
            "input_bindings": [
                {"input": "context", "from_task": "source", "output": "findings"},
                {"input": "context", "from_task": "source", "output": "summary"},
                {"input": "context", "from_task": "source", "output": "attachments"},
            ],
        }
        normalized = store.validate_workflow_tasks([producer, consumer])
        self.assertEqual(
            [item["output"] for item in normalized[1]["input_bindings"]],
            ["findings", "summary", "attachments"],
        )


    def test_multi_select_outputs_from_one_task_with_same_suffix_get_unique_input_files(self):
        workspace = self.data_dir / "same-suffix-input-workspace"
        workspace.mkdir()
        workflow_id = store.create_workflow("same suffix multi input", [
            {
                "id": "collect", "skill": "skill-a",
                "skill_outputs": [
                    {"name": "summary", "path": "reports/summary.md"},
                    {"name": "details", "path": "reports/details.md"},
                ],
            },
            {
                "id": "report", "skill": "skill-document",
                "skill_inputs": [{"name": "context", "required": True}],
                "depends_on": ["collect"],
                "input_bindings": [
                    {"input": "context", "from_task": "collect", "output": "summary"},
                    {"input": "context", "from_task": "collect", "output": "details"},
                ],
            },
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(workspace))
        execution = store.claim()
        collect = store.claim_next_task(execution_id)
        archive_dir = store.DATA / "artifacts" / str(execution_id)
        named_outputs = {}
        for name, relative, content in (
            ("summary", "reports/summary.md", "summary content"),
            ("details", "reports/details.md", "details content"),
        ):
            source = workspace / relative
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text(content, encoding="utf-8")
            with output_files.archive_file(workspace, source, archive_dir, relative) as record:
                artifact_id = store.add_artifacts(execution_id, collect["id"], [record])[0]
                named_outputs[name] = {
                    "artifact_id": artifact_id,
                    "path": relative,
                    "digest": record[-1].hex(),
                    "size": record[3],
                    "task_run_id": collect["id"],
                }
        store.complete_task_run(
            execution_id, collect["id"], "collected", named_outputs=named_outputs
        )
        report = store.claim_next_task(execution_id)
        resolved = report["definition"]["resolved_inputs"]
        self.assertEqual(len(resolved), 2)
        self.assertEqual(
            len({Path(item["target_path"]).name for item in resolved}), 2
        )
        inputs_path, manifest_path = _materialize_inputs(execution, report["id"], resolved)
        materialized = [
            Path(item["target_path"]).read_text(encoding="utf-8")
            for item in resolved
        ]
        self.assertCountEqual(materialized, ["summary content", "details content"])
        manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
        self.assertEqual(len(manifest["inputs"]), 2)

    def test_optional_skill_input_can_remain_unbound_with_multiple_candidates(self):
        tasks = [
            {"id": "source-a", "skill": "skill-a",
             "skill_outputs": [{"name": "findings", "path": "a/findings.json"}]},
            {"id": "source-b", "skill": "skill-b",
             "skill_outputs": [{"name": "findings", "path": "b/findings.json"}]},
            {"id": "report", "skill": "skill-document",
             "skill_inputs": [{"name": "findings", "required": False}],
             "depends_on": ["source-a", "source-b"]},
        ]
        normalized = store.validate_workflow_tasks(tasks)
        self.assertNotIn("input_bindings", normalized[2])

    def test_same_consumer_skill_contract_is_reused_across_workflows(self):
        skills_root = self.data_dir / ".trae" / "skills"
        contracts = {
            "skill-a": """---
name: skill-a
metadata:
  kestra_lite:
    outputs:
      - name: findings
        path: research/findings.json
---
# Producer A
""",
            "skill-b": """---
name: skill-b
metadata:
  kestra_lite:
    outputs:
      - name: findings
        path: research/other-findings.json
---
# Producer B
""",
            "skill-document": """---
name: skill-document
metadata:
  kestra_lite:
    inputs:
      - name: findings
        required: true
---
# Consumer
""",
        }
        for name, markdown in contracts.items():
            skill_dir = skills_root / name
            skill_dir.mkdir(parents=True, exist_ok=True)
            (skill_dir / "SKILL.md").write_text(markdown, encoding="utf-8")

        definitions = web_module.skills_for_workspace()
        consumer = next(item for item in definitions["definitions"] if item["name"] == "skill-document")
        self.assertEqual(consumer["inputs"], [{"name": "findings", "required": True}])

        for workflow_name, producer in (("report-a", "skill-a"), ("report-b", "skill-b")):
            tasks = [
                {"id": "collect", "skill": producer},
                {"id": "report", "skill": "skill-document", "depends_on": ["collect"]},
            ]
            response = web_module._save_workflow(workflow_name, json.dumps(tasks))
            self.assertEqual(response.status_code, 303)
            workflow = next(item for item in store.list_workflows() if item["name"] == workflow_name)
            definition = json.loads(workflow["definition_json"])
            report = next(task for task in definition["tasks"] if task["id"] == "report")
            self.assertEqual(
                report["input_bindings"],
                [{"input": "findings", "from_task": "collect", "output": "findings"}],
            )

    def test_skill_validation_reports_metadata_and_io_contract_results(self):
        valid_path = self.write_skill_contract(
            "valid-skill",
            inputs=[{"name": "source", "required": False}],
            outputs=[{"name": "report", "path": "reports/report.md"}],
        )
        valid_path.write_text(
            valid_path.read_text(encoding="utf-8").replace(
                "name: valid-skill\n", "name: valid-skill\ndescription: Valid test Skill\n"
            ),
            encoding="utf-8",
        )
        legacy_dir = self.data_dir / ".trae" / "skills" / "legacy-skill"
        legacy_dir.mkdir(parents=True, exist_ok=True)
        (legacy_dir / "SKILL.md").write_text("# Legacy Skill\n", encoding="utf-8")
        broken_dir = self.data_dir / ".trae" / "skills" / "broken-skill"
        broken_dir.mkdir(parents=True, exist_ok=True)
        (broken_dir / "SKILL.md").write_text(
            "---\nname: [broken\ndescription: invalid\n---\n",
            encoding="utf-8",
        )

        results = {item["name"]: item for item in web_module.validate_skills()}
        self.assertEqual(results["valid-skill"]["status"], "passed")
        self.assertEqual(results["valid-skill"]["inputs"], [
            {"name": "source", "required": False},
        ])
        self.assertEqual(results["valid-skill"]["outputs"], [
            {"name": "report", "path": "reports/report.md"},
        ])
        self.assertEqual(results["legacy-skill"]["status"], "failed")
        self.assertTrue(any(
            item["code"] == "io_not_declared"
            for item in results["legacy-skill"]["findings"]
        ))
        self.assertEqual(results["broken-skill"]["status"], "failed")
        self.assertTrue(any(
            item["code"] == "skill_format_invalid"
            for item in results["broken-skill"]["findings"]
        ))

    def test_skill_validation_checks_local_resource_links_and_images(self):
        skill_dir = self.data_dir / ".trae" / "skills" / "linked-skill"
        (skill_dir / "references").mkdir(parents=True)
        (skill_dir / "images").mkdir()
        (skill_dir / "references" / "guide.md").write_text("# Guide\n", encoding="utf-8")
        (skill_dir / "images" / "logo.png").write_bytes(b"image")
        (skill_dir / "SKILL.md").write_text(
            "---\nname: linked-skill\ndescription: Skill with local resources\n---\n"
            "[Guide](references/guide.md)\n"
            "![Logo](images/logo.png)\n"
            "[External](https://example.com/docs)\n"
            "[Missing](references/missing.md)\n"
            "[Escape](../outside.md)\n",
            encoding="utf-8",
        )

        result = next(
            item for item in web_module.validate_skills()
            if item["name"] == "linked-skill"
        )
        codes = [item["code"] for item in result["findings"]]
        self.assertEqual(codes.count("resource_missing"), 1)
        self.assertEqual(codes.count("resource_path_unsafe"), 1)
        self.assertNotIn("resource_not_file", codes)
        self.assertEqual(result["status"], "failed")

    def test_skill_validation_ignores_external_and_fragment_only_links(self):
        skill_dir = self.data_dir / ".trae" / "skills" / "external-links"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: external-links\ndescription: External links are allowed\n---\n"
            "[External](https://example.com/docs) [Anchor](#section) [Email](mailto:test@example.com)\n",
            encoding="utf-8",
        )
        result = next(
            item for item in web_module.validate_skills()
            if item["name"] == "external-links"
        )
        self.assertEqual(result["status"], "passed")
        self.assertFalse(any(
            item["code"].startswith("resource_")
            for item in result["findings"]
        ))

    def test_ai_skill_review_accepts_review_json_without_task_status_envelope(self):
        payload = {
            "summary": "Review completed",
            "rating": "needs_improvement",
            "findings": [],
            "io_assessment": {
                "inputs": "合理",
                "outputs": "需要明确",
                "handoff": "可用",
            },
            "checks_not_performed": ["运行时验证"],
        }
        raw = json.dumps(payload, ensure_ascii=False)

        # AI Review has its own result contract; it must not be parsed as
        # the {status, message} envelope used by ordinary Skill executions.
        parsed = skill_review._validate_result(
            skill_review._load_result(raw)
        )
        self.assertEqual(parsed["rating"], "needs_improvement")
        self.assertEqual(parsed["summary"], "Review completed")

    def test_ai_skill_review_accepts_terminal_json_fence(self):
        payload = {
            "summary": "Review completed",
            "rating": "good",
            "findings": [],
            "io_assessment": {
                "inputs": "无文件输入",
                "outputs": "无文件输出",
                "handoff": "不适用",
            },
            "checks_not_performed": [],
        }
        raw = "Review result:\n\u0060\u0060\u0060json\n" + json.dumps(
            payload, ensure_ascii=False
        ) + "\n\u0060\u0060\u0060"

        parsed = skill_review._validate_result(
            skill_review._load_result(raw)
        )
        self.assertEqual(parsed["rating"], "good")

    def test_ai_skill_review_extracts_json_surrounded_by_prose(self):
        payload = {
            "summary": "Review completed",
            "rating": "good",
            "findings": [],
        }
        raw = "Outputting the review JSON.\n" + json.dumps(payload)
        parsed = skill_review._load_review_payload(raw)
        self.assertEqual(parsed["rating"], "good")
        self.assertEqual(parsed["io_assessment"], {
            "inputs": "", "outputs": "", "handoff": ""
        })
        self.assertEqual(parsed["checks_not_performed"], [])

    def test_ai_skill_review_rejects_ambiguous_multiple_review_objects(self):
        first = {"summary": "one", "rating": "good", "findings": []}
        second = {"summary": "two", "rating": "critical", "findings": []}
        raw = json.dumps(first) + "\n" + json.dumps(second)
        with self.assertRaisesRegex(RuntimeError, "多个有效 JSON"):
            skill_review._load_review_payload(raw)

    def test_read_only_sandbox_can_explicitly_use_auto_approval_without_changing_default(self):
        self.assertEqual(resolve_permission_mode("read-only"), "default")
        self.assertEqual(resolve_permission_mode("read-only", "auto"), "auto")
        command = build_acp_command("traecli", "read-only", permission_mode="auto")
        self.assertEqual(command[:4], ["traecli", "--sandbox", "read-only", "--permission-mode"])
        self.assertEqual(command[4], "auto")

    def test_ai_skill_review_result_requires_structured_valid_json(self):
        valid = {
            "summary": "整体清晰，输出契约需要补充。",
            "rating": "needs_improvement",
            "findings": [{
                "severity": "major", "category": "outputs", "title": "输出路径不明确",
                "description": "成功路径没有说明何时生成报告。",
                "evidence": [{"path": "SKILL.md", "line": 12, "excerpt": "生成报告"}],
                "recommendation": "明确报告生成步骤和路径。",
            }],
            "io_assessment": {"inputs": "合理", "outputs": "不完整", "handoff": "可改进"},
            "checks_not_performed": ["运行时执行验证"],
        }
        parsed = skill_review._validate_result(json.dumps(valid, ensure_ascii=False))
        self.assertEqual(parsed["rating"], "needs_improvement")
        self.assertEqual(len(parsed["findings"]), 1)
        with self.assertRaises(ValueError):
            skill_review._validate_result("not json")
        valid["rating"] = "maybe"
        with self.assertRaises(ValueError):
            skill_review._validate_result(json.dumps(valid))

    def test_ai_skill_review_prompt_is_scoped_to_io_contract(self):
        self.assertIn("Inputs", skill_review.REVIEW_PROMPT)
        self.assertIn("Outputs", skill_review.REVIEW_PROMPT)
        self.assertIn("Handoff", skill_review.REVIEW_PROMPT)
        self.assertIn("不要重复报告这些静态检查结果", skill_review.REVIEW_PROMPT)
        self.assertIn("没有文件 Inputs / Outputs 的 Skill 完全可能是正确的", skill_review.REVIEW_PROMPT)
        self.assertIn("不得声称已验证某个具体生产者与消费者能够匹配", skill_review.REVIEW_PROMPT)

    def test_ai_skill_review_findings_only_allow_io_categories(self):
        payload = {
            "summary": "I/O review",
            "rating": "needs_improvement",
            "findings": [{
                "severity": "minor", "category": "handoff", "title": "依赖上游工作区路径",
                "description": "下游 Task 直接访问了上游私有目录。",
                "evidence": [{"path": "SKILL.md", "line": 8, "excerpt": "读取 ../producer/report.md"}],
                "recommendation": "从当前 Task Workspace 中读取平台提供的输入文件。",
            }],
        }
        for category in ("inputs", "outputs", "handoff"):
            payload["findings"][0]["category"] = category
            parsed = skill_review._validate_result(json.dumps(payload, ensure_ascii=False))
            self.assertEqual(parsed["findings"][0]["category"], category)
        payload["findings"][0]["category"] = "maintainability"
        with self.assertRaisesRegex(ValueError, "category"):
            skill_review._validate_result(json.dumps(payload, ensure_ascii=False))

    def test_ai_skill_review_snapshot_copies_regular_files_only(self):
        source = self.data_dir / "skill-source"
        destination = self.data_dir / "review-snapshot"
        (source / "references").mkdir(parents=True)
        (source / "SKILL.md").write_text("# Skill\n", encoding="utf-8")
        (source / "references" / "guide.md").write_text("# Guide\n", encoding="utf-8")
        (source / ".git").mkdir()
        (source / ".git" / "config").write_text("secret", encoding="utf-8")
        (source / ".env").write_text("API_KEY=secret", encoding="utf-8")
        skill_review._snapshot_skill(source, destination)
        self.assertTrue((destination / "SKILL.md").is_file())
        self.assertTrue((destination / "references" / "guide.md").is_file())
        self.assertFalse((destination / ".git").exists())
        self.assertFalse((destination / ".env").exists())

    def test_ai_skill_review_context_embeds_referenced_text_only_within_budget(self):
        workspace = self.data_dir / "review-context"
        (workspace / "references").mkdir(parents=True)
        entry = "Read references/guide.md and image.png."
        (workspace / "SKILL.md").write_text(entry, encoding="utf-8")
        (workspace / "references" / "guide.md").write_text("too long", encoding="utf-8")
        (workspace / "image.png").write_bytes(b"\x89PNG\x00")
        (workspace / "unreferenced.md").write_text("not supplied", encoding="utf-8")
        with patch.object(skill_review, "MAX_REVIEW_SOURCE_CHARS", len(entry) + 3):
            context = json.loads(skill_review._review_context(workspace))
        self.assertEqual(context["sources"], {"SKILL.md": entry, "references/guide.md": "too"})
        self.assertEqual(context["truncated"], ["references/guide.md"])
        self.assertIn("image.png", context["files"])
        self.assertIn("unreferenced.md", context["files"])

    def test_ai_skill_review_records_setup_failure_before_acp_events(self):
        review_id = "no-review-cli"
        store.create_skill_review(review_id, "demo-skill", "SKILL.md")
        with patch.object(skill_review.shutil, "which", return_value=None):
            skill_review._run_review(review_id, "demo-skill", "SKILL.md")
        saved = store.get_skill_review(review_id)
        self.assertEqual(saved["status"], "failed")
        self.assertIn("找不到 traecli", saved["error"])

    def test_ai_skill_review_store_persists_job_state_and_result(self):
        review_id = "review-test-1"
        store.create_skill_review(review_id, "demo-skill", str(self.data_dir / "demo-skill" / "SKILL.md"))
        self.assertEqual(store.get_skill_review(review_id)["status"], "queued")
        self.assertTrue(store.start_skill_review(review_id))
        result = {
            "summary": "Review completed",
            "rating": "good",
            "findings": [],
            "io_assessment": {"inputs": "n/a", "outputs": "n/a", "handoff": "n/a"},
            "checks_not_performed": [],
        }
        store.finish_skill_review(review_id, result)
        saved = store.get_skill_review(review_id)
        self.assertEqual(saved["status"], "succeeded")
        self.assertEqual(saved["result"], result)
        self.assertEqual(store.list_skill_reviews("demo-skill")[0]["id"], review_id)

    def test_ai_skill_review_routes_are_registered(self):
        paths = {route.path for route in app.routes}
        self.assertIn("/skill-checks/{skill_name}/ai-review", paths)
        self.assertIn("/api/skills/reviews/{review_id}", paths)

    def test_skill_validation_page_and_api_routes_are_registered(self):
        response = web_module.skill_checks_page(Request({"type": "http", "method": "GET", "path": "/skill-checks", "headers": []}))
        self.assertEqual(response.template.name, "skills.html")
        self.assertEqual(response.context["total"], len(web_module.validate_skills()))
        self.assertIn("当前 Skill", response.body.decode("utf-8"))
        self.assertEqual(web_module.skill_checks_api()["skills"], web_module.validate_skills())

    def test_skill_inspector_selects_search_matches_and_keeps_old_review_links(self):
        request = Request({"type": "http", "method": "GET", "path": "/skill-checks", "headers": [], "query_string": b""})
        skills = [
            {"name": name, "status": "passed", "inputs": [], "outputs": [], "findings": []}
            for name in ("search-demo", "document-demo")
        ]
        store.create_skill_review("historical-review", "removed-skill", "SKILL.md")
        with patch.object(web_module, "validate_skills", return_value=skills):
            filtered = web_module.skill_checks_page(request, q="DOCUMENT")
            self.assertEqual(filtered.context["skills"], [skills[1]])
            self.assertEqual(filtered.context["selected_name"], "document-demo")
            self.assertEqual(filtered.context["total"], 2)
            historical = web_module.skill_checks_page(request, review_id="historical-review")
            self.assertIsNone(historical.context["selected"])
            self.assertEqual(historical.context["selected_name"], "removed-skill")
            self.assertEqual(historical.context["view"], "review")

    def test_skill_inspector_opens_latest_review_and_pages_saved_history(self):
        request = Request({"type": "http", "method": "GET", "path": "/skill-checks", "headers": [], "query_string": b""})
        skill = {"name": "demo-skill", "status": "passed", "inputs": [], "outputs": [], "findings": []}
        for index in range(12):
            review_id = f"saved-review-{index}"
            store.create_skill_review(review_id, skill["name"], "SKILL.md")
            store.fail_skill_review(review_id, "Example test result")
        with patch.object(web_module, "validate_skills", return_value=[skill]):
            checks = web_module.skill_checks_page(request)
            self.assertIn("查看最近审查", checks.body.decode("utf-8"))
            self.assertIn('aria-label="重新检查 demo-skill"', checks.body.decode("utf-8"))
            self.assertIsNone(checks.context["review"])
            latest = web_module.skill_checks_page(request, view="review")
            self.assertNotIn('aria-label="重新检查 demo-skill"', latest.body.decode("utf-8"))
            self.assertEqual(latest.context["review"]["id"], "saved-review-11")
            self.assertTrue(latest.context["has_more_reviews"])
            older = web_module.skill_checks_page(request, review_id="saved-review-0", review_page=2)
            self.assertEqual([item["id"] for item in older.context["review_history"]], ["saved-review-1", "saved-review-0"])
            self.assertEqual(older.context["review"]["id"], "saved-review-0")

    def test_skill_review_bulk_deletion_validates_entire_selection(self):
        from fastapi import HTTPException

        first, second, active, foreign = ("1" * 32, "2" * 32, "3" * 32, "4" * 32)
        for review_id, scope in [
            (first, "demo-skill"), (second, "demo-skill"),
            (active, "demo-skill"), (foreign, "skill-lab:other"),
        ]:
            store.create_skill_review(review_id, scope, "SKILL.md")
            if review_id != active:
                store.fail_skill_review(review_id, "example result")
        workspace = self.data_dir / "skill-reviews" / f"{first}-snapshot"
        workspace.mkdir(parents=True)

        for invalid_id, expected_status in [(active, 409), (foreign, 404)]:
            with self.assertRaises(HTTPException) as error:
                web_module.delete_skill_ai_reviews(web_module.CSRF, "demo-skill", [first, invalid_id], "")
            self.assertEqual(error.exception.status_code, expected_status)
            self.assertIsNotNone(store.get_skill_review(first))
            self.assertTrue(workspace.is_dir())

        response = web_module.delete_skill_ai_reviews(web_module.CSRF, "demo-skill", [first, second], "")
        self.assertEqual(response.status_code, 303)
        self.assertIn("report=history", response.headers["location"])
        self.assertIsNone(store.get_skill_review(first))
        self.assertIsNone(store.get_skill_review(second))
        self.assertFalse(workspace.exists())
        self.assertIsNotNone(store.get_skill_review(active))
        self.assertIsNotNone(store.get_skill_review(foreign))

    def test_workflow_rejects_windows_path_aliases_in_skill_contracts(self):
        invalid_definitions = [
            [{
                "id": "collect", "skill": "skill-a",
                "skill_outputs": [{"name": "report", "path": ".. /outside.md"}],
            }],
            [{
                "id": "report", "skill": "skill-document",
                "skill_inputs": [{"name": "NUL", "required": True}],
            }],
        ]
        for tasks in invalid_definitions:
            with self.subTest(tasks=tasks), self.assertRaises(ValueError):
                store.validate_workflow_tasks(tasks)

    def test_approval_only_proxies_outputs_from_its_direct_skill_dependency(self):
        tasks = [
            {
                "id": "collect", "skill": "skill-a",
                "skill_outputs": [{"name": "findings", "path": "research/findings.json"}],
            },
            {"id": "transform", "skill": "skill-b", "depends_on": ["collect"]},
            {"id": "review", "type": "approval", "depends_on": ["transform"]},
            {
                "id": "report", "skill": "skill-document",
                "skill_inputs": [{"name": "findings", "required": True}],
                "depends_on": ["review"],
            },
        ]
        normalized = store.validate_workflow_tasks(tasks)
        report = next(task for task in normalized if task["id"] == "report")
        self.assertEqual(report["input_bindings"], [
            {"input": "findings", "from_task": "collect", "output": "findings"},
        ])

    def test_materialized_inputs_preserve_compound_suffixes_and_reject_name_collisions(self):
        workspace = self.data_dir / "compound-input-workspace"
        workspace.mkdir()
        workflow_id = store.create_workflow("compound input", [
            {"id": "collect", "skill": "skill-a"},
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(workspace))
        execution = store.claim()
        task = store.claim_next_task(execution_id)
        source = workspace / "archive.tar.gz"
        source.write_bytes(b"compressed payload")
        archive_dir = store.DATA / "artifacts" / str(execution_id)
        with output_files.archive_file(workspace, source, archive_dir, "archive.tar.gz") as record:
            artifact_id = store.add_artifacts(execution_id, task["id"], [record])[0]
            target = (
                workspace.resolve() / ".kestra" / "inputs" / f"task-run-{task['id']}" / "bundle.tar.gz"
            )
            resolved = {
                "name": "bundle",
                "from_task": "collect",
                "source_task_id": "collect",
                "source_task_run_id": task["id"],
                "artifact_id": artifact_id,
                "artifact_name": "archive.tar.gz",
                "artifact_path": str(record[1]),
                "media_type": record[2],
                "size": record[3],
                "digest": record[-1].hex(),
                "target_path": str(target),
            }
        inputs_path, manifest_path = _materialize_inputs(execution, task["id"], [resolved])
        self.assertEqual((Path(inputs_path) / "bundle.tar.gz").read_bytes(), b"compressed payload")
        _verify_materialized_inputs(inputs_path, [resolved], manifest_path)
        self.assertTrue(Path(manifest_path).is_file())
        Path(manifest_path).write_text('{"tampered":true}', encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "输入清单.*修改"):
            _verify_materialized_inputs(inputs_path, [resolved], manifest_path)
        resumed_inputs_path, resumed_manifest_path = _materialize_inputs(execution, task["id"], [resolved])
        self.assertEqual(
            (Path(resumed_inputs_path) / "bundle.tar.gz").read_bytes(),
            b"compressed payload",
        )
        (Path(resumed_inputs_path) / "bundle.tar.gz").write_bytes(b"modified")
        with self.assertRaisesRegex(RuntimeError, "在执行期间被修改"):
            _verify_materialized_inputs(resumed_inputs_path, [resolved], resumed_manifest_path)

        with self.assertRaisesRegex(RuntimeError, "相同文件名"):
            _materialize_inputs(execution, task["id"] + 1, [
                {"name": "findings", "artifact_name": "findings.json"},
                {"name": "findings.json", "artifact_name": "plain"},
            ])

    def test_materialize_inputs_refuses_to_overwrite_unowned_workspace_files(self):
        workspace = self.data_dir / "unowned-input-workspace"
        input_dir = workspace / ".kestra" / "inputs" / "task-run-77"
        input_dir.mkdir(parents=True)
        protected = input_dir / "keep.txt"
        protected.write_text("user data", encoding="utf-8")
        manifest_path = workspace / ".kestra" / "inputs" / "task-run-77.manifest.json"
        with self.assertRaisesRegex(RuntimeError, "不属于当前 Task Run"):
            _materialize_inputs(
                {"workspace": str(workspace), "id": 1},
                77,
                [{"name": "findings", "artifact_name": "findings.json"}],
            )
        self.assertEqual(protected.read_text(encoding="utf-8"), "user data")
        self.assertFalse(manifest_path.exists())

        empty_workspace = self.data_dir / "unowned-manifest-workspace"
        inputs_root = empty_workspace / ".kestra" / "inputs"
        inputs_root.mkdir(parents=True)
        protected_manifest = inputs_root / "task-run-88.manifest.json"
        protected_manifest.write_text("user manifest", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "不属于当前 Task Run"):
            _materialize_inputs(
                {"workspace": str(empty_workspace), "id": 1},
                88,
                [{"name": "findings", "artifact_name": "findings.json"}],
            )
        self.assertEqual(protected_manifest.read_text(encoding="utf-8"), "user manifest")

    def test_skill_input_names_reject_windows_device_aliases_and_trailing_dots(self):
        for name in ("NUL", "CON.txt", "COM1", "seed."):
            with self.subTest(name=name), self.assertRaises(ValueError):
                store.validate_workflow_tasks([{
                    "id": "consume",
                    "skill": "skill-a",
                    "skill_inputs": [{"name": name, "required": False}],
                }])
        with self.assertRaisesRegex(ValueError, "重复名称"):
            store.validate_workflow_tasks([{
                "id": "consume",
                "skill": "skill-a",
                "skill_inputs": [
                    {"name": "findings", "required": False},
                    {"name": "Findings", "required": False},
                ],
            }])
        with self.assertRaises(ValueError):
            store.validate_workflow_tasks([{
                "id": "produce",
                "skill": "skill-a",
                "skill_outputs": [{"name": "CON", "path": "reports/result.json"}],
            }])

    def test_skill_output_paths_reject_aliases_and_parent_child_conflicts(self):
        invalid_outputs = (
            [
                {"name": "first", "path": "reports/result.json"},
                {"name": "second", "path": "REPORTS/RESULT.JSON"},
            ],
            [
                {"name": "first", "path": "reports"},
                {"name": "second", "path": "reports/result.json"},
            ],
        )
        for outputs in invalid_outputs:
            with self.subTest(outputs=outputs), self.assertRaisesRegex(ValueError, "路径冲突"):
                store.validate_workflow_tasks([{
                    "id": "produce",
                    "skill": "skill-a",
                    "skill_outputs": outputs,
                }])

    def test_backend_parallel_approval_candidates_follow_workflow_order(self):
        tasks = store.validate_workflow_tasks([
            {
                "id": "collect", "skill": "skill-a",
                "skill_outputs": [{"name": "findings", "path": "research/findings.json"}],
            },
            {"id": "review-a", "type": "approval", "depends_on": ["collect"]},
            {"id": "review-b", "type": "approval", "depends_on": ["collect"]},
            {
                "id": "report", "skill": "skill-document",
                "skill_inputs": [{"name": "findings", "required": False}],
                "depends_on": ["review-a", "review-b"],
            },
        ])
        by_id = {task["id"]: task for task in tasks}
        candidates = store._input_candidates(by_id["report"], "findings", by_id, {})
        self.assertEqual(
            [item["from_task"] for item in candidates],
            ["review-a", "review-b"],
        )

    def test_optional_skill_inputs_allow_missing_or_ambiguous_sources(self):
        no_source = store.validate_workflow_tasks([{
            "id": "report",
            "skill": "skill-document",
            "skill_inputs": [{"name": "findings", "required": False}],
        }])
        self.assertNotIn("input_bindings", no_source[0])

        ambiguous = store.validate_workflow_tasks([
            {
                "id": "source-a", "skill": "skill-a",
                "skill_outputs": [{"name": "findings", "path": "a/findings.json"}],
            },
            {
                "id": "source-b", "skill": "skill-b",
                "skill_outputs": [{"name": "findings", "path": "b/findings.json"}],
            },
            {
                "id": "report", "skill": "skill-document",
                "skill_inputs": [{"name": "findings", "required": False}],
                "depends_on": ["source-a", "source-b"],
            },
        ])
        report = next(task for task in ambiguous if task["id"] == "report")
        self.assertNotIn("input_bindings", report)

    def test_parallel_approval_gates_require_an_explicit_input_source(self):
        tasks = [
            {
                "id": "collect", "skill": "skill-a",
                "skill_outputs": [{"name": "findings", "path": "research/findings.json"}],
            },
            {"id": "review-a", "type": "approval", "depends_on": ["collect"]},
            {"id": "review-b", "type": "approval", "depends_on": ["collect"]},
            {
                "id": "report", "skill": "skill-document",
                "skill_inputs": [{"name": "findings", "required": True}],
                "depends_on": ["review-a", "review-b"],
            },
        ]
        with self.assertRaisesRegex(ValueError, "存在多个候选"):
            store.validate_workflow_tasks(tasks)
        tasks[-1]["input_bindings"] = [
            {"input": "findings", "from_task": "review-b", "output": "findings"},
        ]
        normalized = store.validate_workflow_tasks(tasks)
        report = next(task for task in normalized if task["id"] == "report")
        self.assertEqual(report["input_bindings"], tasks[-1]["input_bindings"])

    def test_approval_gate_passes_the_approved_named_artifact_to_downstream(self):
        workspace = self.data_dir / "approval-workspace"
        workspace.mkdir()
        workflow_id = store.create_workflow("approved named input", [
            {
                "id": "collect", "skill": "skill-a",
                "skill_outputs": [{"name": "findings", "path": "research/findings.json"}],
            },
            {"id": "review", "type": "approval", "depends_on": ["collect"]},
            {
                "id": "report", "skill": "skill-document",
                "skill_inputs": [{"name": "findings", "required": True}],
                "depends_on": ["review"],
            },
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(workspace))
        execution = store.claim()
        collect = store.claim_next_task(execution_id)
        source = workspace / "research" / "findings.json"
        source.parent.mkdir(parents=True)
        source.write_text('{"finding":"approved"}', encoding="utf-8")
        archive_dir = store.DATA / "artifacts" / str(execution_id)
        with output_files.archive_file(workspace, source, archive_dir, "research/findings.json") as record:
            artifact_id = store.add_artifacts(execution_id, collect["id"], [record])[0]
            named_outputs = {
                "findings": {
                    "artifact_id": artifact_id, "path": "research/findings.json",
                    "digest": record[-1].hex(), "size": record[3], "task_run_id": collect["id"],
                }
            }
        store.complete_task_run(execution_id, collect["id"], "collected", named_outputs=named_outputs)
        approval = store.claim_next_task(execution_id)
        self.assertEqual(approval["definition"]["type"], "approval")
        store.pause_approval(execution_id, approval["id"])
        pending = json.loads(store.get_execution(execution_id)["pending_input_json"])
        store.resume_execution(execution_id, "approve", "确认资料正确", gate_task_run_id=approval["id"])
        resumed = store.claim()
        self.assertEqual(resumed["id"], execution_id)
        report = store.claim_next_task(execution_id)
        resolved = report["definition"]["resolved_inputs"]
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0]["artifact_id"], artifact_id)
        self.assertEqual(resolved[0]["source_task_id"], "collect")
        self.assertEqual(resolved[0]["source_task_run_id"], collect["id"])
        flow = flow_view(resumed, store.get_task_runs(execution_id))
        report_row = next(row for row in flow["rows"] if row["id"] == report["id"])
        actual_inputs = next(
            field for field in report_row["input_view"]["fields"]
            if field["label"] == "实际输入来源"
        )
        self.assertIn(f"Artifact #{artifact_id}", actual_inputs["text"])
        inputs_path, manifest_path = _materialize_inputs(resumed, report["id"], resolved)
        self.assertEqual(
            (Path(inputs_path) / "findings.json").read_text(encoding="utf-8"),
            '{"finding":"approved"}',
        )
        manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
        self.assertEqual(manifest["inputs"][0]["artifact_id"], artifact_id)
        self.assertEqual(manifest["inputs"][0]["source_task_id"], "collect")
        self.assertEqual(manifest["inputs"][0]["binding_task_id"], "review")
        self.assertEqual(pending["upstream_task_run_id"], collect["id"])


    def test_revision_rebinds_downstream_to_new_approved_artifact_version(self):
        workspace = self.data_dir / "revision-workspace"
        workspace.mkdir()
        workflow_id = store.create_workflow("revision named output", [
            {
                "id": "collect", "skill": "skill-a",
                "skill_outputs": [{"name": "findings", "path": "research/findings.json"}],
            },
            {"id": "review", "type": "approval", "depends_on": ["collect"]},
            {
                "id": "report", "skill": "skill-document",
                "skill_inputs": [{"name": "findings", "required": True}],
                "depends_on": ["review"],
            },
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(workspace))
        store.claim()

        def complete_collection(task, content):
            source = workspace / "research" / "findings.json"
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text(content, encoding="utf-8")
            archive_dir = store.DATA / "artifacts" / str(execution_id)
            with output_files.archive_file(workspace, source, archive_dir, "research/findings.json") as record:
                artifact_id = store.add_artifacts(execution_id, task["id"], [record])[0]
                named = {
                    "findings": {
                        "artifact_id": artifact_id, "path": "research/findings.json",
                        "digest": record[-1].hex(), "size": record[3], "task_run_id": task["id"],
                    }
                }
            store.complete_task_run(execution_id, task["id"], "collected", named_outputs=named)
            return artifact_id

        collect_v1 = store.claim_next_task(execution_id)
        artifact_v1 = complete_collection(collect_v1, '{"version":1}')
        approval_v1 = store.claim_next_task(execution_id)
        store.pause_approval(execution_id, approval_v1["id"])
        pending_v1 = json.loads(store.get_execution(execution_id)["pending_input_json"])
        store.resume_execution(
            execution_id, "revise", "补充最新的接口数据", gate_task_run_id=approval_v1["id"]
        )

        store.claim()
        collect_v2 = store.claim_next_task(execution_id)
        self.assertEqual(collect_v2["attempt"], 2)
        artifact_v2 = complete_collection(collect_v2, '{"version":2}')
        approval_v2 = store.claim_next_task(execution_id)
        store.pause_approval(execution_id, approval_v2["id"])
        pending_v2 = json.loads(store.get_execution(execution_id)["pending_input_json"])
        self.assertEqual(pending_v1["upstream_task_run_id"], collect_v1["id"])
        self.assertEqual(pending_v2["upstream_task_run_id"], collect_v2["id"])
        store.resume_execution(
            execution_id, "approve", "第二版已确认", gate_task_run_id=approval_v2["id"]
        )

        store.claim()
        report = store.claim_next_task(execution_id)
        resolved = report["definition"]["resolved_inputs"][0]
        self.assertNotEqual(artifact_v1, artifact_v2)
        self.assertEqual(resolved["artifact_id"], artifact_v2)
        self.assertEqual(resolved["source_task_run_id"], collect_v2["id"])

    def test_reused_successful_task_keeps_its_named_artifact_binding(self):
        workspace = self.data_dir / "reuse-workspace"
        workspace.mkdir()
        workflow_id = store.create_workflow("reuse named input", [
            {
                "id": "collect", "skill": "skill-a",
                "skill_outputs": [{"name": "findings", "path": "research/findings.json"}],
            },
            {
                "id": "report", "skill": "skill-document",
                "skill_inputs": [{"name": "findings", "required": True}],
                "depends_on": ["collect"],
            },
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(workspace))
        execution = store.claim()
        collect = store.claim_next_task(execution_id)
        source = workspace / "research" / "findings.json"
        source.parent.mkdir(parents=True)
        source.write_text('{"version":1}', encoding="utf-8")
        archive_dir = store.DATA / "artifacts" / str(execution_id)
        with output_files.archive_file(workspace, source, archive_dir, "research/findings.json") as record:
            artifact_id = store.add_artifacts(execution_id, collect["id"], [record])[0]
            named_outputs = {
                "findings": {
                    "artifact_id": artifact_id, "path": "research/findings.json",
                    "digest": record[-1].hex(), "size": record[3], "task_run_id": collect["id"],
                }
            }
        store.complete_task_run(execution_id, collect["id"], "collected", named_outputs=named_outputs)
        report = store.claim_next_task(execution_id)
        store.fail_task_run(execution_id, report["id"], "temporary report failure")
        store.retry_task_run(execution_id, report["id"])
        retried = store.claim()
        reused_collect = next(
            row for row in store.get_task_runs(execution_id)
            if row["external_id"] == "workflow:collect" and row["attempt"] == 2
        )
        self.assertEqual(reused_collect["status"], "succeeded")
        self.assertEqual(reused_collect["reused_from_task_run_id"], collect["id"])
        retried_report = store.claim_next_task(execution_id)
        self.assertEqual(retried_report["definition"]["resolved_inputs"][0]["artifact_id"], artifact_id)
        self.assertEqual(
            retried_report["definition"]["resolved_inputs"][0]["source_task_run_id"],
            collect["id"],
        )



    def test_worker_hands_named_output_file_to_next_skill(self):
        self.write_skill_contract("skill-a", outputs=[
            {"name": "findings", "path": "research/findings.json"},
            {"name": "manifest", "path": "research/manifest.json"},
        ])
        self.write_skill_contract("skill-document", inputs=[
            {"name": "findings", "required": True},
            {"name": "manifest", "required": True},
        ])
        workspace = self.data_dir / "worker-handoff-workspace"
        workspace.mkdir()
        workflow_id = store.create_workflow("worker named handoff", [
            {
                "id": "collect", "skill": "skill-a",
                "skill_outputs": [
                    {"name": "findings", "path": "research/findings.json"},
                    {"name": "manifest", "path": "research/manifest.json"},
                ],
            },
            {
                "id": "report", "skill": "skill-document",
                "skill_inputs": [
                    {"name": "findings", "required": True},
                    {"name": "manifest", "required": True},
                ],
                "depends_on": ["collect"],
            },
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(workspace))

        class FakeAdapter:
            received = None

            def run(self, execution, on_output):
                if execution["skill_name"] == "skill-a":
                    output = workspace / "research" / "findings.json"
                    output.parent.mkdir(parents=True, exist_ok=True)
                    output.write_text('{"topic":"agent workflows"}', encoding="utf-8")
                    (workspace / "research" / "manifest.json").write_text(
                        '{"kind":"source metadata"}', encoding="utf-8"
                    )
                    return completed_turn("collected")
                inputs = Path(execution["inputs_path"])
                self.received = {
                    "content": (inputs / "findings.json").read_text(encoding="utf-8"),
                    "manifest_input": (inputs / "manifest.json").read_text(encoding="utf-8"),
                    "manifest": json.loads(Path(execution["input_manifest_path"]).read_text(encoding="utf-8")),
                }
                return completed_turn("report generated")

        adapter = FakeAdapter()
        with patch("orchestrator.worker.get_agent_adapter", return_value=adapter):
            execute(store.claim())

        self.assertEqual(store.get_execution(execution_id)["status"], "succeeded")
        self.assertEqual(adapter.received["content"], '{"topic":"agent workflows"}')
        self.assertEqual(adapter.received["manifest_input"], '{"kind":"source metadata"}')
        self.assertEqual(adapter.received["manifest"]["inputs"][0]["name"], "findings")
        runs = store.get_task_runs(execution_id)
        report = next(row for row in runs if row["external_id"] == "workflow:report")
        output = json.loads(report["output_json"])
        self.assertEqual(output["text"], "report generated")



    def test_worker_hands_named_outputs_through_agent_task_between_skill_tasks(self):
        self.write_skill_contract(
            "skill-a", outputs=[{"name": "source", "path": "reports/source.md"}]
        )
        self.write_skill_contract(
            "skill-c", inputs=[{"name": "analysis", "required": True}]
        )
        workspace = self.data_dir / "agent-io-handoff-workspace"
        workspace.mkdir()
        workflow_id = store.create_workflow("agent io handoff", [
            {
                "id": "collect", "skill": "skill-a",
                "skill_outputs": [{"name": "source", "path": "reports/source.md"}],
            },
            {
                "id": "analyze", "type": "agent", "skills": ["skill-b"],
                "prompt": "Analyze the supplied source and create a named report.",
                "inputs": [{"name": "source", "required": True}],
                "outputs": [{"name": "analysis", "path": "reports/analysis.md"}],
                "depends_on": ["collect"],
            },
            {
                "id": "report", "skill": "skill-c",
                "skill_inputs": [{"name": "analysis", "required": True}],
                "depends_on": ["analyze"],
            },
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(workspace))
        received = {}

        class FakeAdapter:
            def run(self, task_execution, on_output):
                task_type = task_execution["task_type"]
                if task_type == "skill" and task_execution["skill_name"] == "skill-a":
                    source = workspace / "reports" / "source.md"
                    source.parent.mkdir(parents=True, exist_ok=True)
                    source.write_text("source material", encoding="utf-8")
                    return completed_turn("source collected")
                if task_type == "agent":
                    inputs = Path(task_execution["inputs_path"])
                    received["agent_source"] = (inputs / "source.md").read_text(encoding="utf-8")
                    output = workspace / "reports" / "analysis.md"
                    output.write_text("agent analysis", encoding="utf-8")
                    received["agent_outputs"] = task_execution["skill_outputs"]
                    return completed_turn("analysis complete")
                inputs = Path(task_execution["inputs_path"])
                received["skill_analysis"] = (inputs / "analysis.md").read_text(encoding="utf-8")
                return completed_turn("report complete")

        with patch("orchestrator.worker.get_agent_adapter", return_value=FakeAdapter()):
            execute(store.claim())

        self.assertEqual(store.get_execution(execution_id)["status"], "succeeded")
        self.assertEqual(received["agent_source"], "source material")
        self.assertEqual(received["skill_analysis"], "agent analysis")
        self.assertEqual(received["agent_outputs"], [
            {"name": "analysis", "path": "reports/analysis.md"},
        ])
        runs = store.get_task_runs(execution_id)
        agent_run = next(row for row in runs if row["external_id"] == "workflow:analyze")
        named = json.loads(agent_run["output_json"])["named_outputs"]["analysis"]
        artifact = next(item for item in store.get_artifacts(execution_id) if item["id"] == named["artifact_id"])
        self.assertEqual(artifact["task_run_id"], agent_run["id"])
        self.assertEqual(Path(artifact["path"]).read_text(encoding="utf-8"), "agent analysis")

    def test_worker_rejects_skill_contract_drift_after_workflow_save(self):
        skill_dir = self.data_dir / ".trae" / "skills" / "skill-a"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(
            """---
name: skill-a
metadata:
  kestra_lite:
    outputs:
      - name: findings
        path: research/new-findings.json
---
# Skill A
""",
            encoding="utf-8",
        )
        workspace = self.data_dir / "contract-drift-workspace"
        workspace.mkdir()
        workflow_id = store.create_workflow("contract drift", [
            {
                "id": "collect", "skill": "skill-a",
                "skill_outputs": [{"name": "findings", "path": "research/old-findings.json"}],
            },
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(workspace))
        with patch("orchestrator.worker.get_agent_adapter", side_effect=AssertionError("Agent must not start")):
            execute(store.claim())
        self.assertEqual(store.get_execution(execution_id)["status"], "failed")
        task = next(row for row in store.get_task_runs(execution_id) if row["external_id"] == "workflow:collect")
        self.assertIn("I/O 声明", task["error"])


    def test_worker_requires_resaving_legacy_workflow_when_skill_adds_contract(self):
        self.write_skill_contract(
            "skill-a", outputs=[{"name": "findings", "path": "research/findings.json"}]
        )
        workspace = self.data_dir / "legacy-contract-workspace"
        workspace.mkdir()
        workflow_id = store.create_workflow("legacy without contract snapshot", [
            {"id": "collect", "skill": "skill-a"},
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(workspace))
        with patch("orchestrator.worker.get_agent_adapter", side_effect=AssertionError("Agent must not start")):
            execute(store.claim())
        self.assertEqual(store.get_execution(execution_id)["status"], "failed")
        task = next(
            row for row in store.get_task_runs(execution_id)
            if row["external_id"] == "workflow:collect"
        )
        self.assertIn("I/O 声明", task["error"])


    def test_declared_output_rearchives_identical_content_when_rewritten(self):
        self.write_skill_contract(
            "skill-a", outputs=[{"name": "findings", "path": "research/findings.json"}]
        )
        workspace = self.data_dir / "identical-output-workspace"
        source = workspace / "research" / "findings.json"
        source.parent.mkdir(parents=True)
        source.write_text('{"stable":"same content"}', encoding="utf-8")
        original_stat = source.stat()
        workflow_id = store.create_workflow("identical named output", [
            {
                "id": "collect", "skill": "skill-a",
                "skill_outputs": [{"name": "findings", "path": "research/findings.json"}],
            },
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(workspace))

        class FakeAdapter:
            def run(self, execution, on_output):
                source.write_text('{"stable":"same content"}', encoding="utf-8")
                os.utime(
                    source,
                    ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns + 1_000_000_000),
                )
                return completed_turn("collected")

        with patch("orchestrator.worker.get_agent_adapter", return_value=FakeAdapter()):
            execute(store.claim())

        self.assertEqual(store.get_execution(execution_id)["status"], "succeeded")
        task = next(
            row for row in store.get_task_runs(execution_id)
            if row["external_id"] == "workflow:collect"
        )
        named = json.loads(task["output_json"])["named_outputs"]["findings"]
        artifact = next(item for item in store.get_artifacts(execution_id) if item["id"] == named["artifact_id"])
        self.assertEqual(artifact["task_run_id"], task["id"])
        self.assertEqual(Path(artifact["path"]).read_text(encoding="utf-8"), '{"stable":"same content"}')

    def test_declared_output_missing_after_skill_completion_fails_task(self):
        self.write_skill_contract("skill-a", outputs=[{"name": "findings", "path": "research/findings.json"}])
        self.write_skill_contract("skill-document", inputs=[{"name": "findings", "required": True}])
        workspace = self.data_dir / "missing-output-workspace"
        workspace.mkdir()
        workflow_id = store.create_workflow("missing named output", [
            {
                "id": "collect", "skill": "skill-a",
                "skill_outputs": [{"name": "findings", "path": "research/findings.json"}],
            },
            {
                "id": "report", "skill": "skill-document",
                "skill_inputs": [{"name": "findings", "required": True}],
                "depends_on": ["collect"],
            },
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(workspace))

        class FakeAdapter:
            def run(self, execution, on_output):
                return completed_turn("done without the declared file")

        with patch("orchestrator.worker.get_agent_adapter", return_value=FakeAdapter()):
            execute(store.claim())

        self.assertEqual(store.get_execution(execution_id)["status"], "failed")
        task = next(
            row for row in store.get_task_runs(execution_id)
            if row["external_id"] == "workflow:collect"
        )
        self.assertEqual(task["status"], "failed")
        self.assertIn("声明的输出 'findings' 未生成", task["error"])
        report = next(
            row for row in store.get_task_runs(execution_id)
            if row["external_id"] == "workflow:report"
        )
        self.assertEqual(report["status"], "cancelled")
        self.assertIn("缺少输入 'findings'", report["error"])
        self.assertIn("collect", report["error"])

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
                return completed_turn("  \n")

        with patch("orchestrator.worker.get_agent_adapter", return_value=EmptyOutputAdapter()):
            execute(execution)

        current = store.get_execution(execution_id)
        self.assertEqual(current["status"], "failed")
        self.assertIn("Empty Skill turn message", current["error"])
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
                return completed_turn(f"output:{task_execution['skill_name']}")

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
                return completed_turn("done")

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
        for pattern in [
            "../secret", "/absolute/report.xlsx", r"C:\temp\file", r"..\file",
            "**/*.pdf", ".kestra/inputs/*.json", "reports/.. /secret.pdf",
            "reports/CON.txt", "reports/bad|name.pdf",
        ]:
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

        json_path = self.data_dir / "search-results.json"
        json_content = '{"snippet":"<script>alert(1)</script>","id":9007199254740993,"score":0.12345678901234567890}'
        json_path.write_text(json_content, encoding="utf-8")
        json_id = store.add_artifact(
            execution["id"], task["id"], json_path.name, json_path, "application/octet-stream", json_path.stat().st_size,
        )
        payload = json.loads(web_module.preview_artifact(execution["id"], json_id).body)
        self.assertEqual(payload, {
            "kind": "json",
            "content": '{\n  "snippet": "<script>alert(1)</script>",\n  "id": 9007199254740993,\n'
                       '  "score": 0.12345678901234567890\n}',
            "html": None,
        })
        json_path.write_text('{"unfinished":', encoding="utf-8")
        payload = json.loads(web_module.preview_artifact(execution["id"], json_id).body)
        self.assertEqual(payload["content"], '{"unfinished":')

        archive_path = self.data_dir / "report.zip"
        archive_path.write_bytes(b"PK\x03\x04")
        archive_id = store.add_artifact(
            execution["id"], task["id"], archive_path.name, archive_path, "application/zip", archive_path.stat().st_size,
        )
        with self.assertRaises(Exception) as error:
            web_module.preview_artifact(execution["id"], archive_id)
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
        self.assertEqual(page.count('class="secondary artifact-preview-toggle"'), 2)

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
        prompt = _build_prompt({
            "task_name": "生成组件文档",
            "skill_name": "lp-component-docs",
            "skill_path": "/opt/trae/skills/lp-component-docs/SKILL.md",
            "prompt": "为组件生成文档。",
        }, "python event_cli.py")

        self.assertIn("/opt/trae/skills/lp-component-docs/SKILL.md", prompt)
        self.assertIn("必须先读取这个 SKILL.md", prompt)
        self.assertIn("以该 SKILL.md 所在目录为基准解析", prompt)
        self.assertIn("不要改用其他目录中的同名 Skill", prompt)

    def test_prompt_platform_context_is_shared_across_turns(self):
        execution = {
            "skill_name": "skill-a", "skill_path": "/skills/skill-a/SKILL.md",
            "prompt": "original business request", "interactive": True,
            "workspace": "/workspaces/run-1", "scratch_path": "/scratch/run-1",
            "interaction": {"reply": "A) 确认", "session_id": "session-1"},
            "dependency_outputs": [{"task_id": "source", "name": "source", "text": "large source data"}],
        }
        helper = "python event_cli.py"
        initial = _build_prompt(execution, helper)
        resumed = _build_prompt(execution, helper, resume=True)
        marker = "### 平台执行约束（每轮适用）"
        self.assertEqual(initial.split(marker, 1)[1], resumed.split(marker, 1)[1])
        for prompt in (initial, resumed):
            for value in ("/workspaces/run-1", "/scratch/run-1", helper, "awaiting_input",
                          "不要执行后续 Task", "不虚构阶段"):
                self.assertIn(value, prompt)
            self.assertEqual(prompt.count(helper), 1)
            self.assertEqual(prompt.count("### 平台结果契约"), 1)
        self.assertIn("original business request", initial)
        self.assertIn("large source data", initial)
        self.assertIn("A) 确认", resumed)
        self.assertNotIn("original business request", resumed)
        self.assertNotIn("large source data", resumed)
        ordinary = _build_prompt(dict(execution, interactive=False), helper)
        self.assertIn("当前任务不允许内部人工等待", ordinary)
        self.assertNotIn('"awaiting_input"', ordinary)

    def test_trae_prompt_includes_dependency_outputs(self):
        prompt = _build_prompt({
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


    def test_prompt_includes_named_input_paths_and_provenance(self):
        prompt = _build_prompt({
            "workspace": "/work",
            "task_name": "生成报告",
            "skill_name": "skill-document",
            "prompt": "根据研究结果生成报告。",
            "resolved_inputs": [{
                "name": "findings",
                "target_path": "/work/.kestra/inputs/task-run-12/findings.json",
                "from_task": "review",
                "source_task_id": "collect",
                "source_task_run_id": 7,
                "artifact_id": 19,
                "digest": "abc123",
            }],
            "skill_outputs": [{"name": "report", "path": "output/report.md"}],
        }, "python event_cli.py")
        self.assertIn("findings", prompt)
        self.assertIn("/work/.kestra/inputs/task-run-12/findings.json", prompt)
        self.assertIn("Task collect", prompt)
        self.assertIn("Artifact #19", prompt)
        self.assertIn("优先读取这些文件", prompt)
        self.assertIn("输入副本和清单均为只读", prompt)
        self.assertIn("必须生成并交付的具名输出", prompt)
        self.assertIn("output/report.md", prompt)
        self.assertIn("归档 Artifact 由平台管理", prompt)
        self.assertIn("不属于 Workspace 输出目录", prompt)
        self.assertNotIn("Artifact 路径相对于 Workspace", prompt)

    def test_worker_sigterm_handler_raises_interrupt_for_adapter_cleanup(self):
        from orchestrator.worker import _handle_sigterm

        with self.assertRaisesRegex(KeyboardInterrupt, "Worker received signal"):
            _handle_sigterm(signal.SIGTERM, None)

    def test_skill_tasks_are_always_multi_turn_even_for_legacy_definitions(self):
        normalized = store.validate_workflow_tasks([
            {"id": "default", "skill": "skill-a"},
            {"id": "legacy-single", "skill": "skill-b", "interactive": False},
            {"id": "explicit-multi", "skill": "skill-c", "interactive": True},
        ])
        self.assertEqual([task["interactive"] for task in normalized], [True, True, True])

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
                return completed_turn("done")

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
            return completed_turn("ok")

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
                return completed_turn("This output must not be committed.")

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
                return completed_turn("result-" + execution["skill_name"])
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
                if execution["skill_name"] == "skill-b":
                    return completed_turn("downstream result")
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
                self.assertNotIn(f'href="{artifact_url}"', overview)
                self.assertIn(f'data-preview-url="/api{artifact_url}/preview"', overview)
            outputs = web_module.execution_detail(request, execution_id, tab="outputs").body.decode("utf-8")
            self.assertIn(turn_copy, outputs)
            self.assertIn(f'href="{turn_url}"', outputs)
            for artifact in first["artifacts"]:
                self.assertIn(f'href="/executions/{execution_id}/artifacts/{artifact["id"]}"', outputs)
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
            self.assertNotIn(f'href="/executions/{execution_id}/artifacts/{revised_draft["id"]}"', second_overview)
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

    def test_default_multi_turn_skill_failure_preserves_declared_files(self):
        workflow_id = store.create_workflow("ordinary failure", [
            {"id": "collect", "skill": "skill-a", "output_files": ["draft.md"]},
            {"id": "next", "skill": "skill-b", "depends_on": ["collect"]},
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(self.data_dir))

        class FakeAdapter:
            def run(self, execution, on_output):
                (Path(execution["workspace"]) / "draft.md").write_text("recover me", encoding="utf-8")
                raise RuntimeError("invalid final result")

        with patch("orchestrator.worker.get_agent_adapter", return_value=FakeAdapter()):
            execute(store.claim())
        self.assertEqual(store.get_execution(execution_id)["status"], "failed")
        self.assertIn("invalid final result", store.get_execution(execution_id)["error"])
        artifacts = store.get_artifacts(execution_id)
        self.assertEqual([a["name"] for a in artifacts], ["draft.md"])
        self.assertEqual(Path(artifacts[0]["path"]).read_text(encoding="utf-8"), "recover me")
        downstream = next(row for row in store.get_task_runs(execution_id)
                          if row["task_type"] == "workflow_task" and row["status"] == "cancelled")
        self.assertIsNone(downstream["started_at"])

    def test_interactive_skill_failure_preserves_declared_files(self):
        from orchestrator.adapters.agents.interaction import parse_acp_turn

        workflow_id = store.create_workflow("interactive error", [
            {"id": "collect", "skill": "skill-a", "interactive": True, "output_files": ["draft.md"]},
            {"id": "next", "skill": "skill-b", "depends_on": ["collect"]},
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(self.data_dir))
        class FakeAdapter:
            def run(self, execution, on_output):
                (Path(execution["workspace"]) / "draft.md").write_text("recover me", encoding="utf-8")
                return parse_acp_turn('{"metadata":{"status":"completed","message":"example"}', "session-1", interactive=True)
        with patch("orchestrator.worker.get_agent_adapter", return_value=FakeAdapter()):
            with patch("orchestrator.worker.time.monotonic", side_effect=[10, 15]):
                execute(store.claim())
        execution = store.get_execution(execution_id)
        self.assertEqual(execution["status"], "failed")
        self.assertIn("Expected one JSON result object", execution["error"])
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

    def test_approval_overview_previews_without_download_links(self):
        from starlette.requests import Request

        workflow_id = store.create_workflow("preview approval", [
            {"id": "collect", "skill": "skill-a", "output_files": ["draft.md", "data.csv"]},
            {"id": "review", "type": "approval", "depends_on": ["collect"]},
        ])
        execution_id = store.create_workflow_execution(workflow_id, str(self.data_dir))

        class FakeAdapter:
            def run(self, execution, on_output):
                workspace = Path(execution["workspace"])
                (workspace / "draft.md").write_text("# Draft", encoding="utf-8")
                (workspace / "data.csv").write_text("a,b", encoding="utf-8")
                return completed_turn("draft")

        with patch("orchestrator.worker.get_agent_adapter", return_value=FakeAdapter()):
            execute(store.claim())
        execution = store.get_execution(execution_id)
        self.assertEqual(execution["status"], "awaiting_input")
        pending = json.loads(execution["pending_input_json"])
        request = Request({"type": "http", "path": f"/executions/{execution_id}", "headers": []})
        overview = web_module.execution_detail(request, execution_id).body.decode("utf-8")
        outputs = web_module.execution_detail(request, execution_id, tab="outputs").body.decode("utf-8")
        for artifact in pending["artifacts"]:
            url = f"/executions/{execution_id}/artifacts/{artifact['id']}"
            self.assertNotIn(f'href="{url}"', overview)
            self.assertIn(f'href="{url}"', outputs)
            self.assertIn(f'data-preview-url="/api{url}/preview"', overview)
        self.assertIn("draft.md", overview)
        self.assertIn("data.csv", overview)

    def test_execution_tabs_share_header_and_keep_approval_in_overview(self):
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
                    breadcrumb = html.split('<nav class="crumbs"', 1)[1].split("</nav>", 1)[0]
                    self.assertIn("执行记录", breadcrumb)
                    self.assertIn(f'<strong aria-current="page">#{execution_id}</strong>', breadcrumb)
                    self.assertNotIn("tab-approval", breadcrumb)
                    self.assertNotIn("crumb-topic", breadcrumb)
                    self.assertEqual(breadcrumb.count('class="crumb-divider"'), 2)
                    self.assertIn('id="execution-title"', html)
                    self.assertIn('id="execution-status"', html)
                    if tab == "overview":
                        self.assertNotIn('id="overview-approval-hint"', html)
                        if waiting:
                            self.assertIn('id="confirmation-form"', html)
                        else:
                            self.assertNotIn('id="confirmation-form"', html)
                    else:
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
                return completed_turn("result")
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
        prompt = _build_prompt({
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

    def test_skill_ignores_internal_phase_declarations(self):
        skill = self.data_dir / ".trae" / "skills" / "code-review" / "SKILL.md"
        skill.write_text("# Example\n\n## 阶段一：分析\n等待用户确认\n", encoding="utf-8")
        execution_id = self.create_single_task_execution("code-review", "Run", str(self.data_dir))
        calls = []
        class FakeAdapter:
            def run(self, execution, on_output):
                calls.append(execution)
                return completed_turn("x" * 5000)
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
            "/", "/workflows", "/skills", "/skill-checks", "/api/skills/checks", "/executions/{execution_id}",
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
