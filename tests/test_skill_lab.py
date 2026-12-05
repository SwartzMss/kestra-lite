import io
import json
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path
from starlette.requests import Request
from unittest.mock import patch

from orchestrator import skill_lab
from orchestrator.api import web
from orchestrator.storage import store


SKILL = """---
name: demo-skill
description: A small Skill used by Skill Lab tests.
---
# Demo Skill

Read references/guide.md and produce a concise report.
"""


def make_zip(entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return buffer.getvalue()


class SkillLabTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.data_patch = patch.object(store, "DATA", self.root)
        self.db_patch = patch.object(store, "DB", self.root / "workbench.sqlite3")
        self.data_patch.start()
        self.db_patch.start()
        store.initialize()

    def tearDown(self):
        self.db_patch.stop()
        self.data_patch.stop()
        self.temp_dir.cleanup()

    def import_demo(self):
        return skill_lab.import_skill_zip(
            "demo-skill.zip",
            make_zip({
                "demo-skill/SKILL.md": SKILL,
                "demo-skill/references/guide.md": "# Guide\n\nReference content.\n",
            }),
        )

    def import_suite(self):
        return skill_lab.import_skill_zip(
            "demo-suite.zip",
            make_zip({
                "SKILL.md": SKILL.replace("demo-skill", "root-skill"),
                "skills/wiki-query/SKILL.md": SKILL.replace("demo-skill", "wiki-query"),
                "skills/wiki-query/references/guide.md": "# Query guide\\n",
                "shared/CONTRACT.md": "# Shared suite contract\\n",
            }),
        )

    def import_nested_suite(self):
        return skill_lab.import_skill_zip(
            "nested-suite.zip",
            make_zip({
                "skills/parent/SKILL.md": SKILL.replace("demo-skill", "parent"),
                "skills/parent/nested/SKILL.md": SKILL.replace("demo-skill", "nested"),
                "skills/other/SKILL.md": SKILL.replace("demo-skill", "other"),
            }),
        )

    def test_import_creates_original_and_working_copies_and_runs_static_validation(self):
        session = self.import_demo()
        session_dir = self.root / "skill-lab" / session["session_id"]
        original = session_dir / "original" / "demo-skill"
        working = session_dir / "working" / "demo-skill"

        self.assertEqual(session["skill_name"], "demo-skill")
        self.assertTrue((original / "SKILL.md").is_file())
        self.assertTrue((working / "references" / "guide.md").is_file())
        self.assertEqual((original / "SKILL.md").read_text(encoding="utf-8"), SKILL)
        self.assertEqual((working / "SKILL.md").read_text(encoding="utf-8"), SKILL)
        detail = skill_lab.get_session_detail(session["session_id"])
        self.assertEqual(detail["validation"]["status"], "passed")
        self.assertIsNone(detail["review"])

    def test_session_storage_reports_directory_breakdown_and_review_workspace(self):
        session = self.import_demo()
        session_dir = self.root / "skill-lab" / session["session_id"]
        export_dir = session_dir / "exports"
        export_dir.mkdir()
        (export_dir / "demo-skill.zip").write_bytes(b"exported-package")

        review_id = "1234567890abcdef1234567890abcdef"
        store.create_skill_review(
            review_id, f"skill-lab:{session['session_id']}",
            str(session_dir / "working" / "demo-skill" / "SKILL.md"),
        )
        review_workspace = self.root / "skill-reviews" / f"{review_id}-test"
        review_workspace.mkdir(parents=True)
        (review_workspace / "snapshot.txt").write_bytes(b"review-snapshot")

        storage = skill_lab.get_session_detail(session["session_id"])["storage"]
        expected_skill_bytes = len(SKILL.encode("utf-8")) + len(
            b"# Guide\n\nReference content.\n"
        )

        self.assertEqual(storage["original_bytes"], expected_skill_bytes)
        self.assertEqual(storage["working_bytes"], expected_skill_bytes)
        self.assertEqual(storage["exports_bytes"], len(b"exported-package"))
        self.assertEqual(storage["review_bytes"], len(b"review-snapshot"))
        self.assertGreater(storage["other_bytes"], 0)
        self.assertEqual(
            storage["total_bytes"],
            storage["session_bytes"] + storage["review_bytes"],
        )
        self.assertTrue(storage["total_label"])

    def test_dashboard_summarizes_active_and_reclaimed_storage(self):
        session = self.import_demo()
        session_id = session["session_id"]
        session_dir = self.root / "skill-lab" / session_id
        review_id = "abcdef1234567890abcdef1234567890"
        store.create_skill_review(
            review_id, f"skill-lab:{session_id}",
            str(session_dir / "working" / "demo-skill" / "SKILL.md"),
        )
        self.assertTrue(store.start_skill_review(review_id))
        store.finish_skill_review(review_id, {
            "summary": "completed", "rating": "good", "findings": [],
        })
        review_workspace = self.root / "skill-reviews" / f"{review_id}-test"
        review_workspace.mkdir(parents=True)
        (review_workspace / "snapshot.txt").write_bytes(b"review-snapshot")

        before = skill_lab.get_session_detail(session_id)["storage"]
        dashboard = skill_lab.get_dashboard()
        self.assertEqual(dashboard["storage"]["session_count"], 1)
        self.assertEqual(dashboard["storage"]["active_bytes"], before["total_bytes"])
        self.assertEqual(dashboard["sessions"][0]["storage_bytes"], before["total_bytes"])

        self.assertTrue(skill_lab.delete_session(session_id))
        record = store.get_skill_lab_cleanup_record(session_id)
        self.assertEqual(record["status"], "completed")
        self.assertEqual(record["session_bytes"], before["session_bytes"])
        self.assertEqual(record["review_bytes"], before["review_bytes"])
        self.assertFalse(review_workspace.exists())

        dashboard = skill_lab.get_dashboard()
        self.assertEqual(dashboard["storage"]["session_count"], 0)
        self.assertEqual(dashboard["storage"]["active_bytes"], 0)
        self.assertEqual(dashboard["storage"]["cleanup_count"], 1)
        self.assertEqual(dashboard["storage"]["reclaimed_bytes"], before["total_bytes"])
        self.assertEqual(dashboard["cleanup_records"][0]["session_id"], session_id)
        self.assertEqual(dashboard["cleanup_records"][0]["status_label"], "已完成")

    def test_startup_completes_pending_cleanup_record_after_session_rename(self):
        session = self.import_demo()
        session_id = session["session_id"]
        directory = self.root / "skill-lab" / session_id
        tombstone = directory.parent / f".deleting-{session_id}"
        storage = skill_lab.get_session_detail(session_id)["storage"]
        store.begin_skill_lab_cleanup(
            session_id, session["skill_name"], session["source_filename"],
            session["created_at"], storage["session_bytes"], storage["review_bytes"],
        )
        directory.rename(tombstone)

        store.recover_interrupted_skill_reviews()
        skill_lab.recover_interrupted_jobs()

        record = store.get_skill_lab_cleanup_record(session_id)
        self.assertEqual(record["status"], "completed")
        self.assertEqual(record["session_bytes"], storage["session_bytes"])
        self.assertEqual(record["review_bytes"], storage["review_bytes"])
        self.assertFalse(tombstone.exists())

    def test_startup_cancels_cleanup_intent_when_session_was_not_renamed(self):
        session = self.import_demo()
        session_id = session["session_id"]
        directory = self.root / "skill-lab" / session_id
        storage = skill_lab.get_session_detail(session_id)["storage"]
        store.begin_skill_lab_cleanup(
            session_id, session["skill_name"], session["source_filename"],
            session["created_at"], storage["session_bytes"], storage["review_bytes"],
        )

        skill_lab.recover_interrupted_jobs()

        self.assertTrue(directory.is_dir())
        self.assertIsNone(store.get_skill_lab_cleanup_record(session_id))

    def test_import_rejects_zip_slip_paths_without_writing_outside_session(self):
        archive = make_zip({
            "../outside.txt": "must not escape",
            "demo-skill/SKILL.md": SKILL,
        })
        with self.assertRaisesRegex(ValueError, "不安全"):
            skill_lab.import_skill_zip("demo-skill.zip", archive)
        self.assertFalse((self.root / "outside.txt").exists())
        self.assertEqual(list((self.root / "skill-lab").iterdir()), [])

    def test_import_rejects_symlink_entries(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            info = zipfile.ZipInfo("demo-skill/escape")
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, "../../outside")
            archive.writestr("demo-skill/SKILL.md", SKILL)
        with self.assertRaisesRegex(ValueError, "符号链接"):
            skill_lab.import_skill_zip("demo-skill.zip", buffer.getvalue())

    def test_import_preserves_multi_skill_suite_and_validates_each_skill(self):
        archive = make_zip({
            "llm-wiki/SKILL.md": SKILL.replace("demo-skill", "llm-wiki"),
            "skills/wiki-ingest/SKILL.md": SKILL.replace("demo-skill", "wiki-ingest"),
            "skills/wiki-query/SKILL.md": SKILL.replace("demo-skill", "wiki-query"),
            "skills/wiki-query/references/query.md": "# Query reference\\n",
        })
        session = skill_lab.import_skill_zip("engineer-llm-wiki.zip", archive)
        self.assertEqual(session["package_type"], "suite")
        self.assertEqual(len(session["skills"]), 3)
        detail = skill_lab.get_session_detail(session["session_id"])
        self.assertEqual(len(detail["suite_entries"]), 3)
        self.assertTrue(all(item["validation"]["status"] == "passed" for item in detail["suite_entries"]))
        working = self.root / "skill-lab" / session["session_id"] / "working" / session["skill_name"]
        self.assertTrue((working / "llm-wiki" / "SKILL.md").is_file())
        self.assertTrue((working / "skills" / "wiki-query" / "references" / "query.md").is_file())
        exported, filename = skill_lab.export_skill_zip(session["session_id"])
        self.assertEqual(filename, "engineer-llm-wiki.zip")
        with zipfile.ZipFile(exported) as package:
            names = set(package.namelist())
        self.assertIn(f"{session['skill_name']}/llm-wiki/SKILL.md", names)
        self.assertIn(f"{session['skill_name']}/skills/wiki-query/SKILL.md", names)

    def test_import_requires_at_least_one_skill_entry_point(self):
        with self.assertRaisesRegex(ValueError, "没有找到 SKILL.md"):
            skill_lab.import_skill_zip("no-skills.zip", make_zip({"README.md": "# no skills"}))

    def test_import_accepts_a_root_skill_markdown(self):
        archive = make_zip({
            "SKILL.md": SKILL,
            "references/guide.md": "# Guide\n",
        })
        session = skill_lab.import_skill_zip("demo-skill.zip", archive)
        detail = skill_lab.get_session_detail(session["session_id"])
        self.assertEqual(session["skill_name"], "demo-skill")
        self.assertEqual(detail["validation"]["status"], "passed")

    def test_import_rejects_file_directory_collisions(self):
        archive = make_zip({
            "demo-skill": "not a directory",
            "demo-skill/SKILL.md": SKILL,
        })
        with self.assertRaisesRegex(ValueError, "路径冲突"):
            skill_lab.import_skill_zip("demo-skill.zip", archive)

    def test_optimizer_result_rejects_path_traversal_and_duplicate_paths(self):
        with self.assertRaisesRegex(ValueError, "不安全文件路径"):
            skill_lab._parse_optimizer_result(json.dumps({
                "summary": "bad",
                "changes": [{"path": "../outside.txt", "reason": "bad", "content": "x"}],
            }))
        with self.assertRaisesRegex(ValueError, "重复修改"):
            skill_lab._parse_optimizer_result(json.dumps({
                "summary": "bad",
                "changes": [
                    {"path": "SKILL.md", "reason": "first", "content": "one"},
                    {"path": "skill.md", "reason": "second", "content": "two"},
                ],
            }))

    def test_optimizer_cannot_modify_binary_or_truncated_existing_files(self):
        session = self.import_demo()
        working = self.root / "skill-lab" / session["session_id"] / "working" / "demo-skill"
        (working / "asset.png").write_bytes(b"\\x89PNG\\x00")
        proposal = {
            "changes": [{
                "path": "asset.png", "reason": "rewrite", "content": "not an image",
            }],
        }
        with self.assertRaisesRegex(ValueError, "不能修改未提供完整文本"):
            skill_lab._validate_proposal_targets(
                proposal, working,
                {"sources": {"SKILL.md": SKILL}, "truncated": []},
            )

    def test_optimizer_rejects_case_insensitive_collision_with_existing_files(self):
        session = self.import_demo()
        working = self.root / "skill-lab" / session["session_id"] / "working" / "demo-skill"
        proposal = {
            "changes": [{
                "path": "References/guide.md",
                "reason": "rewrite",
                "content": "# Updated guide\\n",
            }],
        }
        with self.assertRaisesRegex(ValueError, "大小写冲突"):
            skill_lab._validate_proposal_targets(
                proposal, working,
                {
                    "sources": {
                        "SKILL.md": SKILL,
                        "references/guide.md": "# Guide\\n\\nReference content.\\n",
                    },
                    "truncated": [],
                },
            )

    def test_optimizer_rejects_file_directory_conflicts_in_proposals(self):
        session = self.import_demo()
        working = self.root / "skill-lab" / session["session_id"] / "working" / "demo-skill"
        proposal = {
            "changes": [
                {"path": "new-resource", "reason": "add file", "content": "text"},
                {"path": "new-resource/child.md", "reason": "add child", "content": "text"},
            ],
        }
        with self.assertRaisesRegex(ValueError, "文件与目录路径冲突"):
            skill_lab._validate_proposal_targets(
                proposal, working, {"sources": {}, "truncated": []},
            )

    def test_apply_optimization_changes_working_copy_but_preserves_original(self):
        session = self.import_demo()
        metadata = skill_lab._load_session(session["session_id"])
        working = self.root / "skill-lab" / session["session_id"] / "working" / "demo-skill"
        original = self.root / "skill-lab" / session["session_id"] / "original" / "demo-skill"
        updated = SKILL.replace("A small Skill", "An improved Skill")
        metadata["review_id"] = "review-for-proposal"
        metadata["optimization"] = {
            "status": "succeeded",
            "review_id": "review-for-proposal",
            "base_digest": skill_lab._tree_digest(working),
            "applied": False,
            "proposal": {
                "summary": "Clarify the Skill description.",
                "changes": [{
                    "path": "SKILL.md",
                    "reason": "Make the description more precise.",
                    "content": updated,
                }],
                "checks_not_performed": [],
            },
        }
        skill_lab._save_session(metadata)

        with patch.object(store, "get_skill_review", return_value={
            "skill_name": f"skill-lab:{session['session_id']}", "status": "succeeded",
        }):
            validation = skill_lab.apply_optimization(session["session_id"])

        self.assertEqual(validation["status"], "passed", validation)
        self.assertEqual((original / "SKILL.md").read_text(encoding="utf-8"), SKILL)
        self.assertEqual((working / "SKILL.md").read_text(encoding="utf-8"), updated)
        refreshed = skill_lab._load_session(session["session_id"])
        self.assertTrue(refreshed["optimization"]["applied"])
        self.assertEqual(refreshed["working_digest"], skill_lab._tree_digest(working))

    def test_apply_rejects_a_proposal_when_a_new_review_replaces_its_basis(self):
        session = self.import_demo()
        metadata = skill_lab._load_session(session["session_id"])
        working = self.root / "skill-lab" / session["session_id"] / "working" / "demo-skill"
        metadata["review_id"] = "new-review"
        metadata["optimization"] = {
            "status": "succeeded",
            "review_id": "previous-review",
            "base_digest": skill_lab._tree_digest(working),
            "applied": False,
            "proposal": {
                "summary": "old basis",
                "changes": [{"path": "SKILL.md", "reason": "change", "content": SKILL + "\\nChanged.\\n"}],
                "checks_not_performed": [],
            },
        }
        skill_lab._save_session(metadata)

        with self.assertRaisesRegex(ValueError, "AI Review 已更新"):
            skill_lab.apply_optimization(session["session_id"])

    def test_apply_rejects_a_stale_optimization_proposal(self):
        session = self.import_demo()
        metadata = skill_lab._load_session(session["session_id"])
        working = self.root / "skill-lab" / session["session_id"] / "working" / "demo-skill"
        metadata["review_id"] = "review-for-proposal"
        metadata["optimization"] = {
            "status": "succeeded",
            "review_id": "review-for-proposal",
            "base_digest": skill_lab._tree_digest(working),
            "applied": False,
            "proposal": {
                "summary": "stale",
                "changes": [{
                    "path": "SKILL.md", "reason": "change", "content": SKILL + "\nChanged.\n",
                }],
                "checks_not_performed": [],
            },
        }
        skill_lab._save_session(metadata)
        (working / "SKILL.md").write_text(SKILL + "\nManual edit.\n", encoding="utf-8")

        with patch.object(store, "get_skill_review", return_value={
            "skill_name": f"skill-lab:{session['session_id']}", "status": "succeeded",
        }):
            with self.assertRaisesRegex(ValueError, "已发生变化"):
                skill_lab.apply_optimization(session["session_id"])

    def test_export_contains_the_working_copy_under_skill_root(self):
        session = self.import_demo()
        archive_path, filename = skill_lab.export_skill_zip(session["session_id"])
        self.assertEqual(filename, "demo-skill.zip")
        with zipfile.ZipFile(archive_path) as archive:
            self.assertEqual(
                archive.read("demo-skill/SKILL.md").decode("utf-8"),
                SKILL,
            )
            self.assertIn("demo-skill/references/guide.md", archive.namelist())

    def test_lab_review_uses_a_separate_history_scope_from_installed_skills(self):
        session = self.import_demo()
        with patch.object(skill_lab.skill_review, "start_review", return_value="lab-review-id") as start:
            review_id = skill_lab.start_review(session["session_id"])
        self.assertEqual(review_id, "lab-review-id")
        args, kwargs = start.call_args
        self.assertEqual(args[0], "demo-skill")
        self.assertEqual(kwargs["review_key"], f"skill-lab:{session['session_id']}")
        metadata = skill_lab._load_session(session["session_id"])
        working = self.root / "skill-lab" / session["session_id"] / "working" / "demo-skill"
        self.assertEqual(metadata["review_digest"], skill_lab._tree_digest(working))

    def test_suite_review_is_bound_to_one_skill_and_supports_root_entrypoints(self):
        session = self.import_suite()
        detail = skill_lab.get_session_detail(session["session_id"])
        root_skill = next(item for item in detail["suite_entries"] if item["name"] == "root-skill")
        selected_root = next(item for item in detail["suite_entries"] if item["name"] == "wiki-query")
        with patch.object(
            skill_lab.skill_review, "start_review", return_value="suite-review-id",
        ) as start:
            review_id = skill_lab.start_review(session["session_id"], root_skill["id"])
        self.assertEqual(review_id, "suite-review-id")
        args, kwargs = start.call_args
        self.assertEqual(args[0], "root-skill")
        self.assertEqual(Path(args[1]).parent.name, session["skill_name"])
        self.assertEqual(kwargs["review_key"], f"skill-lab:{session['session_id']}")
        self.assertTrue(kwargs["allow_directory_name_mismatch"])
        self.assertEqual(kwargs["exclude_paths"], ["skills/wiki-query"])
        metadata = skill_lab._load_session(session["session_id"])
        state = metadata["suite_state"][root_skill["id"]]
        root = self.root / "skill-lab" / session["session_id"] / "working" / session["skill_name"]
        self.assertEqual(
            state["review_digest"],
            skill_lab._tree_digest(
                root, exclude_paths=skill_lab._suite_skill_exclusions(
                    metadata, next(item for item in metadata["skills"] if item["name"] == "root-skill"),
                ),
            ),
        )
        self.assertNotIn(selected_root["id"], metadata["suite_state"])

    def test_nested_suite_skill_boundaries_are_excluded_from_parent_review_and_optimizer(self):
        session = self.import_nested_suite()
        metadata = skill_lab._load_session(session["session_id"])
        parent = next(item for item in metadata["skills"] if item["name"] == "parent")
        nested = next(item for item in metadata["skills"] if item["name"] == "nested")
        working = self.root / "skill-lab" / session["session_id"] / "working" / session["skill_name"]
        parent_root = working / "skills" / "parent"
        other = next(item for item in metadata["skills"] if item["name"] == "other")
        nested_item = next(item for item in metadata["skills"] if item["name"] == "nested")
        self.assertTrue(skill_lab._suite_skill_paths_overlap(parent, nested_item))
        self.assertFalse(skill_lab._suite_skill_paths_overlap(parent, other))
        excluded = skill_lab._suite_skill_exclusions(metadata, parent)
        self.assertEqual(excluded, ["nested"])
        snapshot = Path(tempfile.mkdtemp())
        try:
            skill_lab.skill_review._snapshot_skill(
                parent_root, snapshot, exclude_paths=excluded,
            )
            self.assertTrue((snapshot / "SKILL.md").is_file())
            self.assertFalse((snapshot / "nested" / "SKILL.md").exists())
        finally:
            import shutil
            shutil.rmtree(snapshot, ignore_errors=True)
        proposal = {
            "changes": [{
                "path": "nested/SKILL.md", "reason": "rewrite nested skill", "content": SKILL,
            }],
        }
        with self.assertRaisesRegex(ValueError, "其他 Skill"):
            skill_lab._validate_proposal_targets(
                proposal, parent_root,
                {"sources": {"SKILL.md": SKILL}, "truncated": []},
                excluded_paths=excluded,
            )

    def test_nested_skill_apply_waits_for_parent_review_to_finish(self):
        session = self.import_nested_suite()
        detail = skill_lab.get_session_detail(session["session_id"])
        parent = next(item for item in detail["suite_entries"] if item["name"] == "parent")
        nested = next(item for item in detail["suite_entries"] if item["name"] == "nested")
        metadata = skill_lab._load_session(session["session_id"])
        working = self.root / "skill-lab" / session["session_id"] / "working" / session["skill_name"]
        parent_root = working / "skills" / "parent"
        nested_root = parent_root / "nested"
        nested_before = (nested_root / "SKILL.md").read_text(encoding="utf-8")
        parent_review_id = "parent-review-active"
        nested_review_id = "nested-review-complete"
        metadata["suite_state"] = {
            parent["id"]: {"review_id": parent_review_id, "optimization": None},
            nested["id"]: {
                "review_id": nested_review_id,
                "review_digest": skill_lab._tree_digest(nested_root),
                "optimization": {
                    "status": "succeeded", "review_id": nested_review_id,
                    "base_digest": skill_lab._tree_digest(nested_root), "applied": False,
                    "proposal": {
                        "summary": "update nested Skill",
                        "changes": [{
                            "path": "SKILL.md", "reason": "update",
                            "content": SKILL.replace("demo-skill", "nested").replace(
                                "A small Skill", "A changed Skill",
                            ),
                        }],
                        "checks_not_performed": [],
                    },
                },
            },
        }
        skill_lab._save_session(metadata)

        def get_review(review_id):
            return {
                "skill_name": f"skill-lab:{session['session_id']}",
                "status": "running" if review_id == parent_review_id else "succeeded",
            }

        with patch.object(store, "get_skill_review", side_effect=get_review):
            with self.assertRaisesRegex(ValueError, "另一个 Skill 正在 AI Review"):
                skill_lab.apply_optimization(session["session_id"], nested["id"])
        self.assertEqual((nested_root / "SKILL.md").read_text(encoding="utf-8"), nested_before)

    def test_suite_apply_rejects_tampered_proposal_into_nested_skill(self):
        session = self.import_nested_suite()
        detail = skill_lab.get_session_detail(session["session_id"])
        parent = next(item for item in detail["suite_entries"] if item["name"] == "parent")
        metadata = skill_lab._load_session(session["session_id"])
        working = self.root / "skill-lab" / session["session_id"] / "working" / session["skill_name"]
        parent_root = working / "skills" / "parent"
        nested_file = parent_root / "nested" / "SKILL.md"
        nested_before = nested_file.read_text(encoding="utf-8")
        review_id = "nested-suite-review"
        excluded = skill_lab._suite_skill_exclusions(metadata, next(
            item for item in metadata["skills"] if item["name"] == "parent"
        ))
        metadata["suite_state"] = {
            parent["id"]: {
                "review_id": review_id,
                "review_digest": skill_lab._tree_digest(parent_root, exclude_paths=excluded),
                "optimization": {
                    "status": "succeeded", "review_id": review_id,
                    "base_digest": skill_lab._tree_digest(parent_root, exclude_paths=excluded),
                    "applied": False,
                    "proposal": {
                        "summary": "invalid cross-Skill change",
                        "changes": [{
                            "path": "nested/SKILL.md", "reason": "tampered", "content": "changed",
                        }],
                        "checks_not_performed": [],
                    },
                },
            },
        }
        skill_lab._save_session(metadata)
        with patch.object(store, "get_skill_review", return_value={
            "skill_name": f"skill-lab:{session['session_id']}", "status": "succeeded",
        }):
            with self.assertRaisesRegex(ValueError, "其他 Skill"):
                skill_lab.apply_optimization(session["session_id"], parent["id"])
        self.assertEqual(nested_file.read_text(encoding="utf-8"), nested_before)

    def test_suite_optimizer_is_queued_for_only_the_selected_skill(self):
        session = self.import_suite()
        detail = skill_lab.get_session_detail(session["session_id"])
        selected = next(item for item in detail["suite_entries"] if item["name"] == "wiki-query")
        root = self.root / "skill-lab" / session["session_id"] / "working" / session["skill_name"]
        selected_root = root / "skills" / "wiki-query"
        review_id = "suite-review-for-optimizer"
        metadata = skill_lab._load_session(session["session_id"])
        metadata["suite_state"] = {
            selected["id"]: {
                "review_id": review_id,
                "review_digest": skill_lab._tree_digest(selected_root),
                "optimization": None,
            },
        }
        skill_lab._save_session(metadata)
        with (
            patch.object(store, "get_skill_review", return_value={
                "skill_name": f"skill-lab:{session['session_id']}", "status": "succeeded",
            }),
            patch.object(skill_lab._EXECUTOR, "submit") as submit,
        ):
            job_id = skill_lab.start_optimization(session["session_id"], selected["id"])
        args = submit.call_args.args
        self.assertIs(args[0], skill_lab._run_optimizer)
        self.assertEqual(args[1], session["session_id"])
        self.assertEqual(args[2], job_id)
        self.assertEqual(args[3], skill_lab._tree_digest(selected_root))
        self.assertEqual(args[4], selected["id"])
        refreshed = skill_lab._load_session(session["session_id"])
        self.assertEqual(
            refreshed["suite_state"][selected["id"]]["optimization"]["status"], "queued",
        )
        self.assertEqual(
            refreshed["suite_state"][selected["id"]]["optimization"]["review_id"], review_id,
        )

    def test_suite_optimizer_apply_changes_only_selected_skill(self):
        session = self.import_suite()
        detail = skill_lab.get_session_detail(session["session_id"])
        selected = next(item for item in detail["suite_entries"] if item["name"] == "wiki-query")
        session_root = self.root / "skill-lab" / session["session_id"]
        working = session_root / "working" / session["skill_name"]
        original = session_root / "original" / session["skill_name"]
        selected_working = working / "skills" / "wiki-query"
        selected_original = original / "skills" / "wiki-query"
        sibling_before = (working / "SKILL.md").read_text(encoding="utf-8")
        shared_before = (working / "shared" / "CONTRACT.md").read_text(encoding="utf-8")
        updated = SKILL.replace("demo-skill", "wiki-query").replace("A small Skill", "A better Skill")
        review_id = "suite-review-for-apply"
        metadata = skill_lab._load_session(session["session_id"])
        metadata["suite_state"] = {
            selected["id"]: {
                "review_id": review_id,
                "review_digest": skill_lab._tree_digest(selected_working),
                "optimization": {
                    "status": "succeeded",
                    "review_id": review_id,
                    "base_digest": skill_lab._tree_digest(selected_working),
                    "applied": False,
                    "proposal": {
                        "summary": "Clarify the selected Skill.",
                        "changes": [{
                            "path": "SKILL.md",
                            "reason": "Make the description clearer.",
                            "content": updated,
                        }],
                        "checks_not_performed": [],
                    },
                },
            },
        }
        skill_lab._save_session(metadata)
        with patch.object(store, "get_skill_review", return_value={
            "skill_name": f"skill-lab:{session['session_id']}", "status": "succeeded",
        }):
            validation = skill_lab.apply_optimization(session["session_id"], selected["id"])
        self.assertEqual(validation["status"], "passed")
        self.assertEqual((selected_working / "SKILL.md").read_text(encoding="utf-8"), updated)
        self.assertEqual(
            (selected_original / "SKILL.md").read_text(encoding="utf-8"),
            SKILL.replace("demo-skill", "wiki-query"),
        )
        self.assertEqual((working / "SKILL.md").read_text(encoding="utf-8"), sibling_before)
        self.assertEqual((working / "shared" / "CONTRACT.md").read_text(encoding="utf-8"), shared_before)
        refreshed = skill_lab._load_session(session["session_id"])
        self.assertTrue(refreshed["suite_state"][selected["id"]]["optimization"]["applied"])
        self.assertEqual(refreshed["working_digest"], skill_lab._tree_digest(working))

    def test_root_skill_optimizer_preserves_nested_skills_and_shared_files(self):
        session = self.import_suite()
        detail = skill_lab.get_session_detail(session["session_id"])
        root_skill = next(item for item in detail["suite_entries"] if item["name"] == "root-skill")
        session_root = self.root / "skill-lab" / session["session_id"]
        working = session_root / "working" / session["skill_name"]
        original = session_root / "original" / session["skill_name"]
        nested_before = (working / "skills" / "wiki-query" / "SKILL.md").read_text(encoding="utf-8")
        shared_before = (working / "shared" / "CONTRACT.md").read_text(encoding="utf-8")
        updated = SKILL.replace("demo-skill", "root-skill").replace("A small Skill", "An improved root Skill")
        metadata = skill_lab._load_session(session["session_id"])
        excluded = skill_lab._suite_skill_exclusions(
            metadata, next(item for item in metadata["skills"] if item["name"] == "root-skill"),
        )
        review_id = "root-suite-review-for-apply"
        metadata["suite_state"] = {
            root_skill["id"]: {
                "review_id": review_id,
                "review_digest": skill_lab._tree_digest(working, exclude_paths=excluded),
                "optimization": {
                    "status": "succeeded",
                    "review_id": review_id,
                    "base_digest": skill_lab._tree_digest(working, exclude_paths=excluded),
                    "applied": False,
                    "proposal": {
                        "summary": "Improve the root Skill.",
                        "changes": [{
                            "path": "SKILL.md", "reason": "Clarify the root Skill.",
                            "content": updated,
                        }],
                        "checks_not_performed": [],
                    },
                },
            },
        }
        skill_lab._save_session(metadata)
        with patch.object(store, "get_skill_review", return_value={
            "skill_name": f"skill-lab:{session['session_id']}", "status": "succeeded",
        }):
            skill_lab.apply_optimization(session["session_id"], root_skill["id"])
        self.assertEqual((working / "SKILL.md").read_text(encoding="utf-8"), updated)
        self.assertEqual((original / "SKILL.md").read_text(encoding="utf-8"), SKILL.replace("demo-skill", "root-skill"))
        self.assertEqual(
            (working / "skills" / "wiki-query" / "SKILL.md").read_text(encoding="utf-8"),
            nested_before,
        )
        self.assertEqual((working / "shared" / "CONTRACT.md").read_text(encoding="utf-8"), shared_before)

    def test_suite_status_reports_review_and_optimizer_per_skill(self):
        session = self.import_suite()
        detail = skill_lab.get_session_detail(session["session_id"])
        selected = next(item for item in detail["suite_entries"] if item["name"] == "wiki-query")
        working = self.root / "skill-lab" / session["session_id"] / "working" / session["skill_name"]
        selected_root = working / "skills" / "wiki-query"
        review_id = "suite-review-status"
        metadata = skill_lab._load_session(session["session_id"])
        metadata["suite_state"] = {
            selected["id"]: {
                "review_id": review_id,
                "review_digest": skill_lab._tree_digest(selected_root),
                "optimization": {"job_id": "suite-job", "status": "running", "applied": False},
            },
        }
        skill_lab._save_session(metadata)
        with patch.object(store, "get_skill_review", return_value={
            "skill_name": f"skill-lab:{session['session_id']}", "status": "succeeded",
        }):
            status = skill_lab.get_session_status(session["session_id"])
        item = next(value for value in status["suite_skills"] if value["id"] == selected["id"])
        self.assertEqual(item["review_status"], "succeeded")
        self.assertTrue(item["review_is_current"])
        self.assertEqual(item["optimization"]["status"], "running")

    def test_delete_session_rejects_running_suite_optimizer(self):
        session = self.import_suite()
        item = skill_lab.get_session_detail(session["session_id"])["suite_entries"][0]
        metadata = skill_lab._load_session(session["session_id"])
        metadata["suite_state"] = {
            item["id"]: {"optimization": {"status": "running", "job_id": "active"}},
        }
        skill_lab._save_session(metadata)
        with self.assertRaisesRegex(ValueError, "Optimizer 正在运行"):
            skill_lab.delete_session(session["session_id"])

    def test_startup_recovers_interrupted_suite_optimizer_jobs(self):
        session = self.import_suite()
        item = skill_lab.get_session_detail(session["session_id"])["suite_entries"][0]
        metadata = skill_lab._load_session(session["session_id"])
        metadata["suite_state"] = {
            item["id"]: {"optimization": {"job_id": "interrupted-suite", "status": "running"}},
        }
        skill_lab._save_session(metadata)
        self.assertEqual(skill_lab.recover_interrupted_jobs(), 1)
        recovered = skill_lab._load_session(session["session_id"])
        optimizer = recovered["suite_state"][item["id"]]["optimization"]
        self.assertEqual(optimizer["status"], "failed")
        self.assertIn("重启", optimizer["error"])

    def test_review_and_apply_do_not_race_with_optimizer_or_review(self):
        session = self.import_demo()
        metadata = skill_lab._load_session(session["session_id"])
        metadata["optimization"] = {"status": "running", "job_id": "active"}
        skill_lab._save_session(metadata)
        with self.assertRaisesRegex(ValueError, "Optimizer 正在读取"):
            skill_lab.start_review(session["session_id"])

        metadata = skill_lab._load_session(session["session_id"])
        working = self.root / "skill-lab" / session["session_id"] / "working" / "demo-skill"
        metadata["optimization"] = {
            "status": "succeeded",
            "base_digest": skill_lab._tree_digest(working),
            "applied": False,
            "proposal": {
                "summary": "update",
                "changes": [{"path": "SKILL.md", "reason": "update", "content": SKILL + "\\nUpdated.\\n"}],
                "checks_not_performed": [],
            },
        }
        metadata["review_id"] = "active-review"
        metadata["optimization"]["review_id"] = "active-review"
        skill_lab._save_session(metadata)
        with patch.object(store, "get_skill_review", return_value={
            "skill_name": f"skill-lab:{session['session_id']}", "status": "running",
        }):
            with self.assertRaisesRegex(ValueError, "AI Review 正在读取"):
                skill_lab.apply_optimization(session["session_id"])

    def test_delete_session_removes_all_session_files_and_review_history(self):
        session = self.import_demo()
        session_dir = self.root / "skill-lab" / session["session_id"]
        export_dir = session_dir / "exports"
        export_dir.mkdir()
        (export_dir / "demo-skill.zip").write_bytes(b"exported skill")

        review_id = "0123456789abcdef0123456789abcdef"
        review_key = f"skill-lab:{session['session_id']}"
        store.create_skill_review(
            review_id, review_key,
            str(session_dir / "working" / "demo-skill" / "SKILL.md"),
        )
        self.assertTrue(store.start_skill_review(review_id))
        store.finish_skill_review(review_id, {
            "summary": "completed", "rating": "good", "findings": [],
        })
        review_workspace = self.root / "skill-reviews" / f"{review_id}-stale"
        review_workspace.mkdir(parents=True)
        (review_workspace / "snapshot.txt").write_text("temporary", encoding="utf-8")

        self.assertTrue(skill_lab.delete_session(session["session_id"]))
        self.assertFalse(review_workspace.exists())
        self.assertFalse(session_dir.exists())
        self.assertIsNone(store.get_skill_review(review_id))
        self.assertEqual(skill_lab.list_sessions(), [])
        with self.assertRaises(FileNotFoundError):
            skill_lab.get_session_detail(session["session_id"])

    def test_delete_session_rejects_running_optimizer(self):
        session = self.import_demo()
        metadata = skill_lab._load_session(session["session_id"])
        metadata["optimization"] = {"status": "running", "job_id": "active"}
        skill_lab._save_session(metadata)
        session_dir = self.root / "skill-lab" / session["session_id"]

        with self.assertRaisesRegex(ValueError, "Optimizer 正在运行"):
            skill_lab.delete_session(session["session_id"])
        self.assertTrue(session_dir.is_dir())
        self.assertTrue((session_dir / "working" / "demo-skill" / "SKILL.md").is_file())

    def test_delete_session_rejects_running_ai_review(self):
        session = self.import_demo()
        review_id = "review-active-delete-test"
        review_key = f"skill-lab:{session['session_id']}"
        session_dir = self.root / "skill-lab" / session["session_id"]
        store.create_skill_review(
            review_id, review_key,
            str(session_dir / "working" / "demo-skill" / "SKILL.md"),
        )
        metadata = skill_lab._load_session(session["session_id"])
        metadata["review_id"] = review_id
        skill_lab._save_session(metadata)

        with self.assertRaisesRegex(ValueError, "AI Review 正在运行"):
            skill_lab.delete_session(session["session_id"])
        self.assertTrue(session_dir.is_dir())
        self.assertEqual(store.get_skill_review(review_id)["status"], "queued")
        store.fail_skill_review(review_id, "test cleanup")

    def test_startup_cleans_interrupted_session_deletions_and_review_history(self):
        session = self.import_demo()
        session_id = session["session_id"]
        session_dir = self.root / "skill-lab" / session_id
        tombstone = session_dir.parent / f".deleting-{session_id}"
        review_id = "fedcba9876543210fedcba9876543210"
        store.create_skill_review(
            review_id, f"skill-lab:{session_id}",
            str(session_dir / "working" / "demo-skill" / "SKILL.md"),
        )
        review_workspace = self.root / "skill-reviews" / f"{review_id}-stale"
        review_workspace.mkdir(parents=True)
        (review_workspace / "snapshot.txt").write_text("temporary", encoding="utf-8")
        session_dir.rename(tombstone)
        # The application marks interrupted AI Reviews failed before recovering
        # Skill Lab session deletions during startup.
        store.recover_interrupted_skill_reviews()

        skill_lab.recover_interrupted_jobs()

        self.assertFalse(tombstone.exists())
        self.assertFalse(review_workspace.exists())
        self.assertIsNone(store.get_skill_review(review_id))
        cleanup_record = store.get_skill_lab_cleanup_record(session_id)
        self.assertEqual(cleanup_record["status"], "completed")
        self.assertGreater(cleanup_record["reclaimed_bytes"], 0)

    def test_startup_recovers_optimizer_jobs_interrupted_by_restart(self):
        session = self.import_demo()
        metadata = skill_lab._load_session(session["session_id"])
        metadata["optimization"] = {
            "job_id": "interrupted",
            "status": "running",
            "applied": False,
        }
        skill_lab._save_session(metadata)

        self.assertEqual(skill_lab.recover_interrupted_jobs(), 1)
        recovered = skill_lab._load_session(session["session_id"])
        self.assertEqual(recovered["optimization"]["status"], "failed")
        self.assertIn("重启", recovered["optimization"]["error"])

    def test_skill_lab_list_and_session_pages_render(self):
        request = Request({
            "type": "http", "method": "GET", "path": "/skill-lab", "headers": [],
        })
        listing = web.skill_lab_page(request)
        self.assertIn("Skill Lab", listing.body.decode("utf-8"))
        self.assertIn("导入 Skill 安装包", listing.body.decode("utf-8"))
        self.assertIn("存储统计", listing.body.decode("utf-8"))
        self.assertIn("当前占用", listing.body.decode("utf-8"))
        self.assertIn("累计已回收", listing.body.decode("utf-8"))
        self.assertIn("清理记录", listing.body.decode("utf-8"))

        session = self.import_demo()
        detail_request = Request({
            "type": "http", "method": "GET",
            "path": f"/skill-lab/{session['session_id']}", "headers": [],
        })
        detail = web.skill_lab_session_page(detail_request, session["session_id"])
        rendered = detail.body.decode("utf-8")
        self.assertIn("demo-skill", rendered)
        self.assertIn("静态检查", rendered)
        self.assertIn("一键检查（静态 + AI）", rendered)
        self.assertIn("删除会话", rendered)
        self.assertIn("确认永久删除", rendered)
        self.assertIn("空间占用", rendered)
        self.assertIn("原始副本", rendered)
        self.assertIn("AI Review 临时文件", rendered)

    def test_suite_session_page_renders_independent_review_and_optimizer_controls(self):
        session = self.import_suite()
        detail_request = Request({
            "type": "http", "method": "GET",
            "path": f"/skill-lab/{session['session_id']}", "headers": [],
        })
        response = web.skill_lab_session_page(detail_request, session["session_id"])
        rendered = response.body.decode("utf-8")
        self.assertIn("逐项审查与优化", rendered)
        self.assertIn("AI Review 此 Skill", rendered)
        self.assertIn(f"/skill-lab/{session['session_id']}/skills/", rendered)
        self.assertIn("/review", rendered)
        self.assertNotIn("/optimize", rendered)  # Available after this Skill's Review succeeds.
        self.assertNotIn("逐项 AI Review 尚未开放", rendered)

    def test_skill_lab_routes_are_registered(self):
        paths = {route.path for route in web.app.routes}
        self.assertIn("/skill-lab", paths)
        self.assertIn("/skill-lab/import", paths)
        self.assertIn("/skill-lab/{session_id}/delete", paths)
        self.assertIn("/skill-lab/{session_id}/review", paths)
        self.assertIn("/skill-lab/{session_id}/optimize", paths)
        self.assertIn("/skill-lab/{session_id}/apply", paths)
        self.assertIn("/skill-lab/{session_id}/skills/{skill_id}/review", paths)
        self.assertIn("/skill-lab/{session_id}/skills/{skill_id}/optimize", paths)
        self.assertIn("/skill-lab/{session_id}/skills/{skill_id}/apply", paths)
        self.assertIn("/skill-lab/{session_id}/export", paths)
        self.assertIn("/api/skill-lab/{session_id}", paths)


if __name__ == "__main__":
    unittest.main()
