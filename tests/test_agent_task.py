"""Focused coverage for Agent Task Skill discovery and invocation events."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator.adapters.agents.prompt import _build_prompt
from orchestrator.event_cli import _resolve_allowed_skill
from orchestrator.skills import resolve_skill
from orchestrator.skill_snapshots import create_skill_snapshot
from orchestrator.storage import store
from orchestrator.api.execution_view import flow_view


class AgentTaskSkillTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.skill_dir = self.home / ".trae" / "skills" / "skill-a"
        self.skill_dir.mkdir(parents=True)
        self.skill_file = self.skill_dir / "SKILL.md"
        self.skill_file.write_text(
            "---\nname: skill-a\ndescription: Analyze a module\n---\n# Skill A\n",
            encoding="utf-8",
        )
        self.patches = [
            patch.object(Path, "home", return_value=self.home),
            patch.object(store, "DATA", self.root / "data"),
            patch.object(store, "DB", self.root / "data" / "workbench.sqlite3"),
        ]
        for item in self.patches:
            item.start()
        store.initialize()

        workflow_id = store.create_workflow("Agent PoC", [{
            "id": "agent",
            "type": "agent",
            "name": "自主分析",
            "agent": "trae",
            "skills": ["skill-a"],
            "prompt": "分析模块并生成结果。",
            "output_files": ["reports/*.md"],
        }])
        self.execution_id = store.create_workflow_execution(
            workflow_id, str(self.workspace), sandbox_mode="workspace-write"
        )
        self.execution = store.claim()
        self.assertEqual(self.execution["id"], self.execution_id)
        self.task = store.claim_next_task(self.execution_id)
        self.assertIsNotNone(self.task)
        self.skill_snapshot = create_skill_snapshot(
            self.workspace, "agent", [resolve_skill("skill-a")]
        )
        store.set_task_skill_snapshot(
            self.execution_id, self.task["id"], self.skill_snapshot
        )
        self.allowed_skill = self.skill_snapshot["skills"][0]
        self.skill_metadata = {
            "description": self.allowed_skill["description"],
            "sha256": self.allowed_skill["sha256"],
            "tree_sha256": self.allowed_skill["tree_sha256"],
        }

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def test_agent_prompt_exposes_only_allowlisted_skill_registry(self):
        execution = {
            "task_type": "agent",
            "task_name": "自主分析",
            "skill_name": "Agent Task",
            "prompt": "分析模块。",
            "allowed_skills": [{
                "name": "skill-a",
                "description": "Analyze a module",
                "path": str(self.skill_file),
                "sha256": hashlib.sha256(self.skill_file.read_bytes()).hexdigest(),
            }],
            "workspace": str(self.workspace),
            "interactive": True,
        }
        prompt = _build_prompt(execution, "python event_cli.py")
        self.assertIn("自主决定是否调用", prompt)
        self.assertIn("skill-a：Analyze a module", prompt)
        self.assertIn("skill-start", prompt)
        self.assertIn("不要扫描或调用其他用户目录中的 Skill", prompt)


    def test_agent_prompt_includes_declared_inputs_and_outputs(self):
        prompt = _build_prompt({
            "task_type": "agent",
            "task_name": "架构分析",
            "skill_name": "Agent Task",
            "prompt": "分析代码。",
            "allowed_skills": [],
            "workspace": str(self.workspace),
            "interactive": True,
            "skill_inputs": [{"name": "source", "required": True}],
            "skill_outputs": [{"name": "analysis", "path": "reports/analysis.md"}],
            "resolved_inputs": [{
                "name": "source",
                "input": "source",
                "target_path": str(self.workspace / ".kestra" / "inputs" / "source.md"),
                "source_task_id": "collect",
                "from_task": "collect",
                "source_task_run_id": 1,
                "artifact_id": 2,
                "digest": "a" * 64,
            }],
        }, "python event_cli.py")
        self.assertIn("声明的输入", prompt)
        self.assertIn("source（必需）", prompt)
        self.assertIn("已绑定并提供", prompt)
        self.assertIn("analysis：reports/analysis.md", prompt)
        self.assertIn("平台会校验并归档这些文件", prompt)

    def test_skill_registry_rejects_a_symlinked_skill_entry_file(self):
        outside = self.root / "external" / "SKILL.md"
        outside.parent.mkdir(parents=True)
        outside.write_text("# External Skill\\n", encoding="utf-8")
        self.skill_file.unlink()
        try:
            self.skill_file.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("Symbolic links are unavailable in this environment.")
        with self.assertRaisesRegex(ValueError, "cannot be a symbolic link"):
            resolve_skill("skill-a")

    def test_skill_registry_checks_allowlist_and_skill_snapshot(self):
        manifest = [self.allowed_skill]
        with patch.dict("os.environ", {"KESTRA_ALLOWED_SKILLS": json.dumps(manifest)}):
            entry, path, markdown = _resolve_allowed_skill("skill-a")
            self.assertEqual(entry["sha256"], self.allowed_skill["sha256"])
            self.assertEqual(path, Path(self.allowed_skill["path"]))
            self.assertIn("# Skill A", markdown)
            with self.assertRaisesRegex(ValueError, "not allowed"):
                _resolve_allowed_skill("skill-b")

            # The source installation may change while a task is paused; the snapshot stays fixed.
            self.skill_file.write_text("# changed source\\n", encoding="utf-8")
            _, _, stable_markdown = _resolve_allowed_skill("skill-a")
            self.assertIn("# Skill A", stable_markdown)

            snapshot_file = Path(self.allowed_skill["directory"]) / "references" / "guide.md"
            snapshot_file.parent.mkdir(parents=True, exist_ok=True)
            snapshot_file.write_text("tampered", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "snapshot changed"):
                _resolve_allowed_skill("skill-a")

    def test_skill_invocation_events_are_scoped_and_visible_in_execution_tree(self):
        skill_call_id = store.record_agent_event(self.execution_id, {
            "event": "skill_started",
            "task_run_id": self.task["id"],
            "step_id": "call-1",
            "name": "skill-a",
            "input": {
                "description": "Analyze a module",
                **self.skill_metadata,
            },
        })
        store.record_agent_event(self.execution_id, {
            "event": "skill_completed",
            "task_run_id": self.task["id"],
            "step_id": "call-1",
            "output": {"text": "分析完成"},
        })
        rows = store.get_task_runs(self.execution_id)
        call = next(row for row in rows if row["id"] == skill_call_id)
        self.assertEqual(call["task_type"], "skill_call")
        self.assertEqual(call["status"], "succeeded")
        self.assertEqual(call["parent_id"], self.task["id"])

        view = flow_view(store.get_execution(self.execution_id), rows)
        visible = next(row for row in view["rows"] if row["id"] == skill_call_id)
        self.assertEqual(visible["name"], "Skill · skill-a")
        self.assertEqual(visible["status"], "succeeded")

    def test_skill_calls_can_own_nested_progress_and_close_it_on_completion(self):
        skill_call_id = store.record_agent_event(self.execution_id, {
            "event": "skill_started",
            "task_run_id": self.task["id"],
            "step_id": "call-nested",
            "name": "skill-a",
            "input": self.skill_metadata,
        })
        nested_id = store.record_agent_event(self.execution_id, {
            "event": "step_started",
            "task_run_id": self.task["id"],
            "step_id": "inspect",
            "name": "检查关键文件",
            "parent_step_id": "call-nested",
        })
        store.record_agent_event(self.execution_id, {
            "event": "skill_completed",
            "task_run_id": self.task["id"],
            "step_id": "call-nested",
            "output": {"text": "分析完成"},
        })
        rows = store.get_task_runs(self.execution_id)
        nested = next(row for row in rows if row["id"] == nested_id)
        self.assertEqual(nested["parent_id"], skill_call_id)
        self.assertEqual(nested["status"], "cancelled")

    def test_execution_cancellation_closes_running_skill_calls(self):
        skill_call_id = store.record_agent_event(self.execution_id, {
            "event": "skill_started",
            "task_run_id": self.task["id"],
            "step_id": "cancel-me",
            "name": "skill-a",
            "input": self.skill_metadata,
        })
        with store.connection(write=True) as db:
            db.execute(
                "UPDATE executions SET status = 'cancelling' WHERE id = ?",
                (self.execution_id,),
            )
        store.finish_cancel_execution(
            self.execution_id, self.execution["root_task_run_id"]
        )
        rows = store.get_task_runs(self.execution_id)
        call = next(row for row in rows if row["id"] == skill_call_id)
        self.assertEqual(call["status"], "cancelled")

    def test_agent_task_rejects_duplicate_active_skill_call_ids(self):
        event = {
            "event": "skill_started",
            "task_run_id": self.task["id"],
            "step_id": "duplicate",
            "name": "skill-a",
            "input": self.skill_metadata,
        }
        store.record_agent_event(self.execution_id, event)
        with self.assertRaisesRegex(store.Conflict, "already running"):
            store.record_agent_event(self.execution_id, event)

    def test_skill_invocation_event_must_match_the_persisted_snapshot(self):
        metadata = dict(self.skill_metadata)
        metadata["tree_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "does not match the persisted"):
            store.record_agent_event(self.execution_id, {
                "event": "skill_started",
                "task_run_id": self.task["id"],
                "step_id": "tampered",
                "name": "skill-a",
                "input": metadata,
            })

    def test_agent_task_cannot_replace_its_persisted_skill_snapshot(self):
        changed = json.loads(json.dumps(self.skill_snapshot))
        changed["skills"][0]["tree_sha256"] = "0" * 64
        with self.assertRaisesRegex(store.Conflict, "already been fixed"):
            store.set_task_skill_snapshot(
                self.execution_id, self.task["id"], changed
            )

    def test_agent_task_cannot_report_a_skill_outside_its_allowlist(self):
        with self.assertRaisesRegex(ValueError, "not in this Agent Task"):
            store.record_agent_event(self.execution_id, {
                "event": "skill_started",
                "task_run_id": self.task["id"],
                "step_id": "call-forbidden",
                "name": "skill-b",
            })

    def test_skill_task_cannot_emit_dynamic_skill_invocation_events(self):
        workflow_id = store.create_workflow("Fixed Skill", [{
            "id": "run", "type": "skill", "skill": "skill-a", "prompt": "run"
        }])
        execution_id = store.create_workflow_execution(
            workflow_id, str(self.workspace), sandbox_mode="workspace-write"
        )
        store.claim()
        task = store.claim_next_task(execution_id)
        with self.assertRaisesRegex(store.Conflict, "only accepted from an Agent Task"):
            store.record_agent_event(execution_id, {
                "event": "skill_started",
                "task_run_id": task["id"],
                "step_id": "dynamic-call",
                "name": "skill-a",
            })


if __name__ == "__main__":
    unittest.main()
