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

    def test_import_accepts_multi_skill_suite_and_preserves_package_tree(self):
        names = (
            "llm-wiki", "wiki-ingest", "wiki-query", "wiki-update",
            "wiki-lint", "wiki-init", "wiki-publish",
        )
        entries = {
            "llm-wiki/SKILL.md": SKILL.replace("demo-skill", "llm-wiki"),
            "llm-wiki/references/architecture.md": "# Architecture\n",
        }
        for name in names[1:]:
            entries[f"skills/{name}/SKILL.md"] = SKILL.replace("demo-skill", name)
            entries[f"skills/{name}/references/guide.md"] = f"# {name}\n"
        archive = make_zip(entries)

        session = skill_lab.import_skill_zip("engineer-llm-wiki-skill.zip", archive)
        session_dir = self.root / "skill-lab" / session["session_id"]
        original = session_dir / "original" / "engineer-llm-wiki-skill"
        working = session_dir / "working" / "engineer-llm-wiki-skill"

        self.assertEqual(session["package_type"], "suite")
        self.assertEqual(len(session["skills"]), 7)
        self.assertEqual(session["entry_skill_path"], "llm-wiki")
        self.assertTrue((original / "llm-wiki" / "SKILL.md").is_file())
        self.assertTrue((working / "skills" / "wiki-query" / "references" / "guide.md").is_file())
        detail = skill_lab.get_session_detail(session["session_id"])
        self.assertEqual(detail["active_skill"]["path"], "llm-wiki")
        self.assertEqual(detail["validation"]["status"], "passed")
        self.assertEqual(len(detail["skill_entries"]), 7)
        self.assertTrue(all(item["status"] == "passed" for item in detail["skill_entries"]))

        child = skill_lab.get_session_detail(
            session["session_id"], skill_path="skills/wiki-query",
        )
        self.assertEqual(child["active_skill"]["name"], "wiki-query")
        self.assertEqual(child["validation"]["status"], "passed")

        archive_path, filename = skill_lab.export_skill_zip(session["session_id"])
        self.assertEqual(filename, "engineer-llm-wiki-skill.zip")
        with zipfile.ZipFile(archive_path) as exported:
            self.assertIn("llm-wiki/SKILL.md", exported.namelist())
            self.assertIn("skills/wiki-query/SKILL.md", exported.namelist())
            self.assertEqual(
                exported.read("skills/wiki-query/SKILL.md").decode("utf-8"),
                SKILL.replace("demo-skill", "wiki-query"),
            )

    def test_import_does_not_strip_a_meaningful_skills_directory(self):
        archive = make_zip({
            "skills/wiki-ingest/SKILL.md": SKILL.replace("demo-skill", "wiki-ingest"),
            "skills/wiki-query/SKILL.md": SKILL.replace("demo-skill", "wiki-query"),
        })
        session = skill_lab.import_skill_zip("skills-only.zip", archive)
        working = self.root / "skill-lab" / session["session_id"] / "working" / "skills-only"
        self.assertTrue((working / "skills" / "wiki-ingest" / "SKILL.md").is_file())
        self.assertTrue((working / "skills" / "wiki-query" / "SKILL.md").is_file())
        self.assertEqual(
            {item["path"] for item in session["skills"]},
            {"skills/wiki-ingest", "skills/wiki-query"},
        )
        self.assertFalse(any(item["entrypoint"] for item in session["skills"]))

    def test_import_rejects_duplicate_skill_names_inside_a_suite(self):
        archive = make_zip({
            "skills/wiki-query/SKILL.md": SKILL.replace("demo-skill", "wiki-query"),
            "plugins/wiki-query/SKILL.md": SKILL.replace("demo-skill", "wiki-query"),
        })
        with self.assertRaisesRegex(ValueError, "重复 Skill name"):
            skill_lab.import_skill_zip("duplicate-suite.zip", archive)

    def test_import_suite_strips_one_common_archive_wrapper(self):
        archive = make_zip({
            "package/llm-wiki/SKILL.md": SKILL.replace("demo-skill", "llm-wiki"),
            "package/skills/wiki-query/SKILL.md": SKILL.replace("demo-skill", "wiki-query"),
        })
        session = skill_lab.import_skill_zip("package.zip", archive)
        working = self.root / "skill-lab" / session["session_id"] / "working" / "package"
        self.assertTrue((working / "llm-wiki" / "SKILL.md").is_file())
        self.assertTrue((working / "skills" / "wiki-query" / "SKILL.md").is_file())
        archive_path, _filename = skill_lab.export_skill_zip(session["session_id"])
        with zipfile.ZipFile(archive_path) as exported:
            self.assertIn("package/llm-wiki/SKILL.md", exported.namelist())
            self.assertIn("package/skills/wiki-query/SKILL.md", exported.namelist())

    def test_suite_review_uses_selected_skill_and_full_package_context(self):
        names = ("llm-wiki", "wiki-ingest", "wiki-query")
        entries = {"llm-wiki/SKILL.md": SKILL.replace("demo-skill", "llm-wiki")}
        for name in names[1:]:
            entries[f"skills/{name}/SKILL.md"] = SKILL.replace("demo-skill", name)
        session = skill_lab.import_skill_zip("suite.zip", make_zip(entries))
        with patch.object(skill_lab.skill_review, "start_review", return_value="suite-review-id") as start:
            review_id = skill_lab.start_review(session["session_id"], skill_path="skills/wiki-query")
        self.assertEqual(review_id, "suite-review-id")
        args, kwargs = start.call_args
        self.assertEqual(args[0], "wiki-query")
        self.assertTrue(Path(args[1]).as_posix().endswith("working/suite/skills/wiki-query/SKILL.md"))
        self.assertEqual(kwargs["review_key"], f"skill-lab:{session['session_id']}")
        self.assertTrue(Path(kwargs["context_root"]).as_posix().endswith("working/suite"))
        self.assertEqual(kwargs["entry_relative_path"], "skills/wiki-query/SKILL.md")
        metadata = skill_lab._load_session(session["session_id"])
        state = metadata["skill_states"]["skills/wiki-query"]
        self.assertEqual(state["review_id"], "suite-review-id")
        self.assertEqual(state["review_digest"], skill_lab._tree_digest(
            self.root / "skill-lab" / session["session_id"] / "working" / "suite"
        ))

    def test_suite_static_check_allows_sibling_skill_links_but_blocks_package_escape(self):
        root_skill = (
            SKILL.replace("demo-skill", "llm-wiki")
            + "\n[Query Skill](../skills/wiki-query/SKILL.md)\n"
            + "[Outside](../../outside.md)\n"
        )
        archive = make_zip({
            "llm-wiki/SKILL.md": root_skill,
            "skills/wiki-query/SKILL.md": SKILL.replace("demo-skill", "wiki-query"),
        })
        session = skill_lab.import_skill_zip("suite.zip", archive)
        detail = skill_lab.get_session_detail(session["session_id"])
        codes = [item["code"] for item in detail["validation"]["findings"]]
        self.assertEqual(codes.count("resource_path_unsafe"), 1)
        self.assertNotIn("resource_missing", codes)

    def test_suite_root_skill_keeps_its_declared_name_and_excludes_child_skill_edits(self):
        archive = make_zip({
            "SKILL.md": SKILL.replace("demo-skill", "suite-root"),
            "skills/wiki-query/SKILL.md": SKILL.replace("demo-skill", "wiki-query"),
        })
        session = skill_lab.import_skill_zip("suite.zip", archive)
        self.assertEqual(session["entry_skill_path"], ".")
        self.assertEqual(
            next(item["name"] for item in session["skills"] if item["path"] == "."),
            "suite-root",
        )
        detail = skill_lab.get_session_detail(session["session_id"])
        self.assertEqual(detail["active_skill"]["name"], "suite-root")
        self.assertEqual(detail["validation"]["status"], "passed")

        working = self.root / "skill-lab" / session["session_id"] / "working" / "suite"
        proposal = {"changes": [{
            "path": "skills/wiki-query/SKILL.md",
            "reason": "wrong target",
            "content": "modified",
        }]}
        with self.assertRaisesRegex(ValueError, "其他 Skill"):
            skill_lab._validate_proposal_targets(
                proposal, working,
                {"sources": {"SKILL.md": SKILL}, "truncated": []},
                excluded_prefixes=["skills/wiki-query"],
            )

    def test_suite_review_snapshot_uses_nested_entrypoint_and_sibling_skill_context(self):
        entries = {
            "llm-wiki/SKILL.md": SKILL.replace("demo-skill", "llm-wiki") + "\nSee ../skills/wiki-query/SKILL.md and references/guide.md.\n",
            "llm-wiki/references/guide.md": "# Guide\n",
            "skills/wiki-query/SKILL.md": SKILL.replace("demo-skill", "wiki-query"),
        }
        session = skill_lab.import_skill_zip("suite.zip", make_zip(entries))
        working = self.root / "skill-lab" / session["session_id"] / "working" / "suite"
        with tempfile.TemporaryDirectory() as temp:
            snapshot = Path(temp) / "snapshot"
            snapshot.mkdir()
            skill_lab.skill_review._snapshot_skill(
                working, snapshot, "llm-wiki/SKILL.md",
            )
            context = json.loads(skill_lab.skill_review._review_context(
                snapshot, "llm-wiki/SKILL.md",
            ))
        self.assertEqual(context["entry_point"], "llm-wiki/SKILL.md")
        self.assertIn("llm-wiki/references/guide.md", context["sources"])
        self.assertIn("skills/wiki-query/SKILL.md", context["sources"])

    def test_suite_optimizer_cannot_modify_sibling_skills(self):
        entries = {
            "llm-wiki/SKILL.md": SKILL.replace("demo-skill", "llm-wiki"),
            "skills/wiki-query/SKILL.md": SKILL.replace("demo-skill", "wiki-query"),
            "skills/wiki-ingest/SKILL.md": SKILL.replace("demo-skill", "wiki-ingest"),
        }
        session = skill_lab.import_skill_zip("suite.zip", make_zip(entries))
        working = self.root / "skill-lab" / session["session_id"] / "working" / "suite"
        proposal = {"changes": [{
            "path": "skills/wiki-query/notes.md",
            "reason": "add note",
            "content": "note",
        }]}
        skill_lab._validate_proposal_targets(
            proposal, working,
            {"sources": {}, "truncated": []},
            allowed_prefix="skills/wiki-query",
        )
        proposal["changes"][0]["path"] = "skills/wiki-ingest/SKILL.md"
        with self.assertRaisesRegex(ValueError, "当前选中 Skill"):
            skill_lab._validate_proposal_targets(
                proposal, working,
                {"sources": {}, "truncated": []},
                allowed_prefix="skills/wiki-query",
            )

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

        self.assertEqual(validation["status"], "passed")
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

        suite = skill_lab.import_skill_zip("suite.zip", make_zip({
            "llm-wiki/SKILL.md": SKILL.replace("demo-skill", "llm-wiki"),
            "skills/wiki-query/SKILL.md": SKILL.replace("demo-skill", "wiki-query"),
        }))
        suite_request = Request({
            "type": "http", "method": "GET",
            "path": f"/skill-lab/{suite['session_id']}", "headers": [],
        })
        suite_detail = web.skill_lab_session_page(suite_request, suite["session_id"])
        suite_rendered = suite_detail.body.decode("utf-8")
        self.assertIn("套件中的 Skills", suite_rendered)
        self.assertIn("llm-wiki", suite_rendered)
        self.assertIn("wiki-query", suite_rendered)
        self.assertIn("入口 Skill", suite_rendered)

    def test_skill_lab_routes_are_registered(self):
        paths = {route.path for route in web.app.routes}
        self.assertIn("/skill-lab", paths)
        self.assertIn("/skill-lab/import", paths)
        self.assertIn("/skill-lab/{session_id}/delete", paths)
        self.assertIn("/skill-lab/{session_id}/review", paths)
        self.assertIn("/skill-lab/{session_id}/optimize", paths)
        self.assertIn("/skill-lab/{session_id}/apply", paths)
        self.assertIn("/skill-lab/{session_id}/export", paths)
        self.assertIn("/api/skill-lab/{session_id}", paths)


if __name__ == "__main__":
    unittest.main()
