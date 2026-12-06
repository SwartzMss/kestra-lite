import io
import json
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path
from fastapi import HTTPException
from starlette.requests import Request
from unittest.mock import patch

from orchestrator import skill_lab, skill_review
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

    def import_optimizer_suite(self):
        return skill_lab.import_skill_zip(
            "demo-suite.zip",
            make_zip({
                "SKILL.md": SKILL.replace("demo-skill", "root-skill"),
                "references/guide.md": "# Root Skill guide\\n",
                "skills/wiki-query/SKILL.md": SKILL.replace("demo-skill", "wiki-query"),
                "skills/wiki-query/references/guide.md": "# Query guide\\n",
                "shared/CONTRACT.md": "# Shared suite contract\\n",
            }),
        )

    def import_nested_optimizer_suite(self):
        return skill_lab.import_skill_zip(
            "nested-suite.zip",
            make_zip({
                "skills/parent/SKILL.md": SKILL.replace("demo-skill", "parent"),
                "skills/parent/nested/SKILL.md": SKILL.replace("demo-skill", "nested"),
                "skills/other/SKILL.md": SKILL.replace("demo-skill", "other"),
            }),
        )

    def finish_review(self, session_id, skill_root, review_id):
        store.create_skill_review(
            review_id, f"skill-lab:{session_id}", str(skill_root / "SKILL.md"),
        )
        self.assertTrue(store.start_skill_review(review_id))
        store.finish_skill_review(review_id, {
            "summary": "Review completed",
            "rating": "good",
            "findings": [],
        })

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

    def test_installed_skill_copy_can_inspect_an_invalid_contract(self):
        installed = self.root / ".trae" / "skills" / "demo-skill"
        (installed / "references").mkdir(parents=True)
        invalid_skill = SKILL.replace(
            "\n---\n# Demo Skill", "\nmetadata:\n  kestra_lite:\n    inputs: invalid\n---\n# Demo Skill",
        )
        (installed / "SKILL.md").write_text(invalid_skill, encoding="utf-8")
        (installed / "references" / "guide.md").write_text("# Guide", encoding="utf-8")
        (installed / ".env").write_text("LOCAL_ONLY=1", encoding="utf-8")
        review_id = "installed-old-review"
        store.create_skill_review(review_id, "demo-skill", str(installed / "SKILL.md"))

        with patch("orchestrator.skills.Path.home", return_value=self.root):
            with self.assertRaises(HTTPException) as pending:
                web.create_skill_optimization_copy("demo-skill", web.CSRF, review_id)
            self.assertEqual(pending.exception.status_code, 409)
            self.assertEqual(skill_lab.get_dashboard()["sessions"], [])
            store.start_skill_review(review_id)
            store.finish_skill_review(review_id, {"summary": "Older review"})
            response = web.create_skill_optimization_copy("demo-skill", web.CSRF, review_id)

        self.assertEqual(response.status_code, 303)
        session_id = response.headers["location"].rsplit("/", 1)[-1]
        detail = skill_lab.get_session_detail(session_id)
        working = self.root / "skill-lab" / session_id / "working" / "demo-skill"
        self.assertEqual(detail["validation"]["status"], "failed")
        self.assertIsNone(detail["review"])
        self.assertEqual((working / "references" / "guide.md").read_text(encoding="utf-8"), "# Guide")
        self.assertFalse((working / ".env").exists())
        (working / "SKILL.md").write_text(SKILL, encoding="utf-8")
        self.assertEqual((installed / "SKILL.md").read_text(encoding="utf-8"), invalid_skill)

    def test_installed_suite_copy_opens_the_selected_skill(self):
        installed = self.root / ".trae" / "skills" / "demo-skill"
        child = installed / "child"
        child.mkdir(parents=True)
        (installed / "SKILL.md").write_text(SKILL, encoding="utf-8")
        (child / "SKILL.md").write_text(SKILL.replace("demo-skill", "child"), encoding="utf-8")
        review_id = "installed-suite-review"
        store.create_skill_review(review_id, "demo-skill", str(installed / "SKILL.md"))
        store.start_skill_review(review_id)
        store.finish_skill_review(review_id, {"summary": "Suite source", "source_digest": skill_review.source_digest(installed)})

        with patch("orchestrator.skills.Path.home", return_value=self.root):
            response = web.create_skill_optimization_copy("demo-skill", web.CSRF, review_id)

        location, query = response.headers["location"].split("?")
        self.assertEqual(query, "skill=demo-skill")
        session_id = location.rsplit("/", 1)[-1]
        suite = skill_lab.get_session_detail(session_id)["suite_entries"]
        self.assertEqual({item["name"] for item in suite}, {"demo-skill", "child"})
        self.assertTrue(all(item["review"] is None for item in suite))

    def test_installed_copy_reuses_a_report_only_for_matching_files(self):
        installed = self.root / ".trae" / "skills" / "demo-skill"
        (installed / "references").mkdir(parents=True)
        entry = installed / "SKILL.md"
        entry.write_text(SKILL, encoding="utf-8")
        (installed / "references" / "guide.md").write_text("# Guide", encoding="utf-8")
        review_id = "installed-current-review"
        store.create_skill_review(review_id, "demo-skill", str(entry))
        store.start_skill_review(review_id)
        store.finish_skill_review(review_id, {"summary": "Report", "source_digest": skill_review.source_digest(installed)})

        with patch("orchestrator.skills.Path.home", return_value=self.root):
            matching = web.create_skill_optimization_copy("demo-skill", web.CSRF, review_id)
            entry.write_text(SKILL + "\nUpdated.", encoding="utf-8")
            changed = web.create_skill_optimization_copy("demo-skill", web.CSRF, review_id)

        first_id = matching.headers["location"].rsplit("/", 1)[-1]
        first = skill_lab.get_session_detail(first_id)
        self.assertTrue(first["review_is_current"])
        self.assertNotEqual(first["review"]["id"], review_id)
        self.assertEqual(first["review"]["result"]["summary"], "Report")
        second_id = changed.headers["location"].rsplit("/", 1)[-1]
        self.assertIsNone(skill_lab.get_session_detail(second_id)["review"])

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

    def test_dashboard_summarizes_current_storage_after_cleanup(self):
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
        self.assertEqual(dashboard["sessions"], [])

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

    def test_optimizer_rejects_new_nested_skill_entrypoints(self):
        session = self.import_demo()
        working = self.root / "skill-lab" / session["session_id"] / "working" / "demo-skill"
        context = {"sources": {"SKILL.md": SKILL}, "truncated": []}

        with self.assertRaisesRegex(ValueError, "不能创建新的 Skill 入口"):
            skill_lab._validate_proposal_targets(
                {
                    "changes": [{
                        "path": "new-skill/SKILL.md",
                        "reason": "attempt to add an untracked Skill",
                        "content": SKILL,
                    }],
                },
                working,
                context,
            )

        # Updating the selected Skill's own entry point remains supported.
        skill_lab._validate_proposal_targets(
            {
                "changes": [{
                    "path": "SKILL.md",
                    "reason": "update the current Skill",
                    "content": SKILL,
                }],
            },
            working,
            context,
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

    def test_suite_reviews_are_independent_per_skill(self):
        archive = make_zip({
            "suite/one/SKILL.md": SKILL.replace("demo-skill", "one"),
            "suite/two/SKILL.md": SKILL.replace("demo-skill", "two"),
        })
        session = skill_lab.import_skill_zip("suite.zip", archive)
        with patch.object(skill_lab.skill_review, "start_review", side_effect=["review-one", "review-two"]) as start:
            self.assertEqual(skill_lab.start_review(session["session_id"], "one"), "review-one")
            self.assertEqual(skill_lab.start_review(session["session_id"], "two"), "review-two")
        self.assertEqual(start.call_count, 2)
        first_args, first_kwargs = start.call_args_list[0]
        second_args, second_kwargs = start.call_args_list[1]
        self.assertEqual(first_args[0], "one")
        self.assertEqual(Path(first_args[1]).name, "SKILL.md")
        self.assertEqual(Path(first_args[1]).parent.name, "one")
        self.assertEqual(second_args[0], "two")
        self.assertEqual(Path(second_args[1]).name, "SKILL.md")
        self.assertEqual(Path(second_args[1]).parent.name, "two")
        self.assertEqual(first_kwargs["review_key"], second_kwargs["review_key"])
        metadata = skill_lab._load_session(session["session_id"])
        self.assertEqual(metadata["suite_reviews"]["one"]["review_id"], "review-one")
        self.assertEqual(metadata["suite_reviews"]["two"]["review_id"], "review-two")
        review_key = f"skill-lab:{session['session_id']}"
        for name, review_id in (("one", "11111111111111111111111111111111"), ("two", "22222222222222222222222222222222")):
            skill_root = self.root / "skill-lab" / session["session_id"] / "working" / "suite" / "suite" / name
            store.create_skill_review(review_id, review_key, str(skill_root / "SKILL.md"))
            self.assertTrue(store.start_skill_review(review_id))
            store.finish_skill_review(review_id, {
                "summary": f"{name} review", "rating": "good", "findings": [],
            })
            metadata = skill_lab._load_session(session["session_id"])
            metadata["suite_reviews"][name]["review_id"] = review_id
            metadata["suite_reviews"][name]["review_digest"] = skill_lab._tree_digest(skill_root)
            skill_lab._save_session(metadata)
        detail = skill_lab.get_session_detail(session["session_id"])
        self.assertEqual([item["review"]["id"] for item in detail["suite_entries"]], [
            "11111111111111111111111111111111", "22222222222222222222222222222222",
        ])
        self.assertTrue(all(item["review_is_current"] for item in detail["suite_entries"]))
        self.assertFalse(detail["suite_review_active"])
        metadata = skill_lab._load_session(session["session_id"])
        _directory, _original, working = skill_lab._session_dirs(metadata)
        changed = working / "suite" / "one" / "SKILL.md"
        changed.write_text(SKILL + "\nChanged.\n", encoding="utf-8")
        detail = skill_lab.get_session_detail(session["session_id"])
        self.assertFalse(detail["suite_entries"][0]["review_is_current"])
        self.assertTrue(detail["suite_entries"][1]["review_is_current"])

    def test_suite_root_skill_review_allows_package_directory_name(self):
        archive = make_zip({
            "SKILL.md": SKILL.replace("demo-skill", "root-skill"),
            "nested/SKILL.md": SKILL.replace("demo-skill", "nested"),
        })
        session = skill_lab.import_skill_zip("suite.zip", archive)
        with patch.object(skill_lab.skill_review, "start_review", side_effect=["root-review", "nested-review"]) as start:
            self.assertEqual(skill_lab.start_review(session["session_id"], "root-skill"), "root-review")
            self.assertEqual(skill_lab.start_review(session["session_id"], "nested"), "nested-review")
        self.assertTrue(start.call_args_list[0].kwargs["allow_directory_name_mismatch"])
        self.assertFalse(start.call_args_list[1].kwargs["allow_directory_name_mismatch"])

    def test_suite_review_rejects_unknown_skill_and_requires_explicit_selection(self):
        session = self.import_demo()
        suite = make_zip({
            "suite/one/SKILL.md": SKILL.replace("demo-skill", "one"),
            "suite/two/SKILL.md": SKILL.replace("demo-skill", "two"),
        })
        session = skill_lab.import_skill_zip("suite.zip", suite)
        with self.assertRaisesRegex(ValueError, "请指定"):
            skill_lab.start_review(session["session_id"])
        with self.assertRaisesRegex(ValueError, "不属于当前套件"):
            skill_lab.start_review(session["session_id"], "not-in-suite")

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

    def test_startup_rolls_back_an_uncommitted_apply_transaction(self):
        session = self.import_demo()
        session_id = session["session_id"]
        session_dir = self.root / "skill-lab" / session_id
        working = session_dir / "working" / "demo-skill"
        token = "a" * 32
        candidate = working.parent / f".{working.name}.candidate-{token}"
        backup = working.parent / f".{working.name}.backup-{token}"
        updated = SKILL.replace("A small Skill", "An uncommitted update")

        # Simulate a process exit after the candidate replaced the working directory,
        # but before the apply transaction was committed to session metadata.
        working.rename(backup)
        candidate.mkdir()
        (candidate / "SKILL.md").write_text(updated, encoding="utf-8")
        candidate.rename(working)
        metadata = skill_lab._load_session(session_id)
        metadata["optimization"] = {"status": "succeeded", "applied": False}
        metadata["apply_transaction"] = {
            "token": token, "skill_id": None, "state": "pending",
        }
        skill_lab._save_session(metadata)

        self.assertEqual(skill_lab.recover_interrupted_jobs(), 1)

        self.assertEqual((working / "SKILL.md").read_text(encoding="utf-8"), SKILL)
        self.assertFalse(backup.exists())
        self.assertFalse(candidate.exists())
        recovered = skill_lab._load_session(session_id)
        self.assertNotIn("apply_transaction", recovered)

    def test_startup_keeps_a_committed_apply_and_removes_its_backup(self):
        session = self.import_demo()
        session_id = session["session_id"]
        session_dir = self.root / "skill-lab" / session_id
        working = session_dir / "working" / "demo-skill"
        token = "b" * 32
        candidate = working.parent / f".{working.name}.candidate-{token}"
        backup = working.parent / f".{working.name}.backup-{token}"
        updated = SKILL.replace("A small Skill", "A committed update")

        working.rename(backup)
        candidate.mkdir()
        (candidate / "SKILL.md").write_text(updated, encoding="utf-8")
        candidate.rename(working)
        metadata = skill_lab._load_session(session_id)
        metadata["optimization"] = {"status": "succeeded", "applied": True}
        metadata["apply_transaction"] = {
            "token": token, "skill_id": None, "state": "committed",
        }
        skill_lab._save_session(metadata)

        self.assertEqual(skill_lab.recover_interrupted_jobs(), 1)

        self.assertEqual((working / "SKILL.md").read_text(encoding="utf-8"), updated)
        self.assertFalse(backup.exists())
        recovered = skill_lab._load_session(session_id)
        self.assertNotIn("apply_transaction", recovered)

    def test_startup_rolls_back_an_interrupted_suite_skill_apply(self):
        session = self.import_optimizer_suite()
        session_id = session["session_id"]
        selected = next(
            item for item in skill_lab.get_session_detail(session_id)["suite_entries"]
            if item["name"] == "wiki-query"
        )
        working = self.root / "skill-lab" / session_id / "working" / session["skill_name"]
        skill_root = working / "skills" / "wiki-query"
        token = "c" * 32
        candidate = skill_root.parent / f".{skill_root.name}.candidate-{token}"
        backup = skill_root.parent / f".{skill_root.name}.backup-{token}"
        original = (skill_root / "SKILL.md").read_text(encoding="utf-8")

        skill_root.rename(backup)
        candidate.mkdir()
        (candidate / "SKILL.md").write_text("uncommitted replacement", encoding="utf-8")
        candidate.rename(skill_root)
        metadata = skill_lab._load_session(session_id)
        metadata["apply_transaction"] = {
            "token": token, "skill_id": selected["id"], "state": "pending",
        }
        skill_lab._save_session(metadata)

        self.assertEqual(skill_lab.recover_interrupted_jobs(), 1)

        self.assertEqual((skill_root / "SKILL.md").read_text(encoding="utf-8"), original)
        self.assertFalse(backup.exists())
        self.assertNotIn("apply_transaction", skill_lab._load_session(session_id))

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
        self.assertIn("Skill 检测", listing.body.decode("utf-8"))
        self.assertIn("导入 Skill 安装包", listing.body.decode("utf-8"))
        self.assertIn("存储统计", listing.body.decode("utf-8"))
        self.assertIn("当前占用", listing.body.decode("utf-8"))
        self.assertIn("当前会话", listing.body.decode("utf-8"))
        self.assertNotIn("累计已回收", listing.body.decode("utf-8"))
        self.assertNotIn("清理记录", listing.body.decode("utf-8"))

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

    def test_suite_optimizer_is_queued_for_only_the_selected_skill(self):
        session = self.import_optimizer_suite()
        detail = skill_lab.get_session_detail(session["session_id"])
        selected = next(item for item in detail["suite_entries"] if item["name"] == "wiki-query")
        working = self.root / "skill-lab" / session["session_id"] / "working" / session["skill_name"]
        selected_root = working / "skills" / "wiki-query"
        review_id = "11111111111111111111111111111111"
        self.finish_review(session["session_id"], selected_root, review_id)
        metadata = skill_lab._load_session(session["session_id"])
        metadata["suite_reviews"] = {
            "wiki-query": {
                "review_id": review_id,
                "review_digest": skill_lab._tree_digest(selected_root),
            },
        }
        skill_lab._save_session(metadata)

        with patch.object(skill_lab._EXECUTOR, "submit") as submit:
            job_id = skill_lab.start_optimization(session["session_id"], selected["id"])

        args = submit.call_args.args
        self.assertIs(args[0], skill_lab._run_optimizer)
        self.assertEqual(args[1], session["session_id"])
        self.assertEqual(args[2], job_id)
        self.assertEqual(args[3], skill_lab._tree_digest(selected_root))
        self.assertEqual(args[4], selected["id"])
        refreshed = skill_lab._load_session(session["session_id"])
        optimizer = refreshed["suite_optimizations"][selected["id"]]
        self.assertEqual(optimizer["status"], "queued")
        self.assertEqual(optimizer["review_id"], review_id)
        status = skill_lab.get_session_status(session["session_id"])
        self.assertIn("review_status", status)
        self.assertIn("optimization", status)
        status_item = next(item for item in status["suite_skills"] if item["id"] == selected["id"])
        self.assertEqual(status_item["optimization"]["status"], "queued")

    def test_suite_optimizer_apply_changes_only_selected_skill(self):
        session = self.import_optimizer_suite()
        detail = skill_lab.get_session_detail(session["session_id"])
        selected = next(item for item in detail["suite_entries"] if item["name"] == "wiki-query")
        session_root = self.root / "skill-lab" / session["session_id"]
        working = session_root / "working" / session["skill_name"]
        original = session_root / "original" / session["skill_name"]
        selected_working = working / "skills" / "wiki-query"
        selected_original = original / "skills" / "wiki-query"
        root_skill_before = (working / "SKILL.md").read_text(encoding="utf-8")
        shared_before = (working / "shared" / "CONTRACT.md").read_text(encoding="utf-8")
        original_selected = (selected_original / "SKILL.md").read_text(encoding="utf-8")
        updated = SKILL.replace("demo-skill", "wiki-query").replace(
            "A small Skill", "An improved query Skill",
        )
        review_id = "22222222222222222222222222222222"
        self.finish_review(session["session_id"], selected_working, review_id)
        metadata = skill_lab._load_session(session["session_id"])
        digest = skill_lab._tree_digest(selected_working)
        metadata["suite_reviews"] = {
            "wiki-query": {"review_id": review_id, "review_digest": digest},
        }
        metadata["suite_optimizations"] = {
            selected["id"]: {
                "job_id": "optimizer-job",
                "status": "succeeded",
                "review_id": review_id,
                "base_digest": digest,
                "applied": False,
                "proposal": {
                    "summary": "Clarify the selected Skill.",
                    "changes": [{
                        "path": "SKILL.md",
                        "reason": "Improve the entry point description.",
                        "content": updated,
                    }],
                    "checks_not_performed": [],
                },
            },
        }
        skill_lab._save_session(metadata)

        validation = skill_lab.apply_optimization(session["session_id"], selected["id"])

        self.assertEqual(validation["status"], "passed")
        self.assertEqual((selected_working / "SKILL.md").read_text(encoding="utf-8"), updated)
        self.assertEqual((selected_original / "SKILL.md").read_text(encoding="utf-8"), original_selected)
        self.assertEqual((working / "SKILL.md").read_text(encoding="utf-8"), root_skill_before)
        self.assertEqual((working / "shared" / "CONTRACT.md").read_text(encoding="utf-8"), shared_before)
        refreshed = skill_lab._load_session(session["session_id"])
        self.assertTrue(refreshed["suite_optimizations"][selected["id"]]["applied"])
        self.assertEqual(refreshed["working_digest"], skill_lab._tree_digest(working))

    def test_parent_optimizer_excludes_nested_skill_and_rejects_cross_skill_targets(self):
        session = self.import_nested_optimizer_suite()
        metadata = skill_lab._load_session(session["session_id"])
        parent = next(item for item in metadata["skills"] if item["name"] == "parent")
        nested = next(item for item in metadata["skills"] if item["name"] == "nested")
        other = next(item for item in metadata["skills"] if item["name"] == "other")
        working = self.root / "skill-lab" / session["session_id"] / "working" / session["skill_name"]
        parent_root = working / "skills" / "parent"
        excluded = skill_lab._suite_skill_exclusions(metadata, parent)
        self.assertEqual(excluded, ["nested"])
        self.assertTrue(skill_lab._suite_skill_paths_overlap(parent, nested))
        self.assertFalse(skill_lab._suite_skill_paths_overlap(parent, other))

        before = skill_lab._tree_digest(parent_root, exclude_paths=excluded)
        nested_file = parent_root / "nested" / "SKILL.md"
        nested_file.write_text(nested_file.read_text(encoding="utf-8") + "\\nChanged outside parent scope.\\n", encoding="utf-8")
        self.assertEqual(skill_lab._tree_digest(parent_root, exclude_paths=excluded), before)

        with tempfile.TemporaryDirectory() as snapshot_dir:
            snapshot = Path(snapshot_dir)
            skill_lab.skill_review._snapshot_skill(parent_root, snapshot, exclude_paths=excluded)
            self.assertTrue((snapshot / "SKILL.md").is_file())
            self.assertFalse((snapshot / "nested" / "SKILL.md").exists())

        proposal = {
            "changes": [{
                "path": "nested/SKILL.md",
                "reason": "attempt to modify a sibling Skill",
                "content": SKILL,
            }],
        }
        context = {"sources": {"SKILL.md": SKILL}, "truncated": []}
        with self.assertRaisesRegex(ValueError, "其他 Skill"):
            skill_lab._validate_proposal_targets(
                proposal, parent_root, context, excluded_paths=excluded,
            )

    def test_nested_skill_apply_waits_for_overlapping_parent_review(self):
        session = self.import_nested_optimizer_suite()
        detail = skill_lab.get_session_detail(session["session_id"])
        parent = next(item for item in detail["suite_entries"] if item["name"] == "parent")
        nested = next(item for item in detail["suite_entries"] if item["name"] == "nested")
        working = self.root / "skill-lab" / session["session_id"] / "working" / session["skill_name"]
        parent_root = working / "skills" / "parent"
        nested_root = parent_root / "nested"
        parent_review_id = "33333333333333333333333333333333"
        nested_review_id = "44444444444444444444444444444444"
        self.finish_review(session["session_id"], nested_root, nested_review_id)
        store.create_skill_review(
            parent_review_id, f"skill-lab:{session['session_id']}", str(parent_root / "SKILL.md"),
        )
        self.assertTrue(store.start_skill_review(parent_review_id))
        metadata = skill_lab._load_session(session["session_id"])
        metadata["suite_reviews"] = {
            "parent": {
                "review_id": parent_review_id,
                "review_digest": skill_lab._tree_digest(parent_root, exclude_paths=["nested"]),
            },
            "nested": {
                "review_id": nested_review_id,
                "review_digest": skill_lab._tree_digest(nested_root),
            },
        }
        nested_digest = skill_lab._tree_digest(nested_root)
        metadata["suite_optimizations"] = {
            nested["id"]: {
                "job_id": "nested-optimizer",
                "status": "succeeded",
                "review_id": nested_review_id,
                "base_digest": nested_digest,
                "applied": False,
                "proposal": {
                    "summary": "Update nested Skill.",
                    "changes": [{
                        "path": "SKILL.md",
                        "reason": "Update nested Skill.",
                        "content": SKILL.replace("demo-skill", "nested").replace("A small Skill", "Updated nested Skill"),
                    }],
                    "checks_not_performed": [],
                },
            },
        }
        skill_lab._save_session(metadata)
        with self.assertRaisesRegex(ValueError, "另一个 Skill 正在 AI Review"):
            skill_lab.apply_optimization(session["session_id"], nested["id"])
        self.assertTrue((nested_root / "SKILL.md").is_file())
        store.fail_skill_review(parent_review_id, "test cleanup")

    def test_root_skill_optimizer_preserves_nested_skills_and_shared_files(self):
        session = self.import_optimizer_suite()
        detail = skill_lab.get_session_detail(session["session_id"])
        root_skill = next(item for item in detail["suite_entries"] if item["name"] == "root-skill")
        session_root = self.root / "skill-lab" / session["session_id"]
        working = session_root / "working" / session["skill_name"]
        original = session_root / "original" / session["skill_name"]
        nested_file = working / "skills" / "wiki-query" / "SKILL.md"
        shared_file = working / "shared" / "CONTRACT.md"
        nested_before = nested_file.read_text(encoding="utf-8")
        shared_before = shared_file.read_text(encoding="utf-8")
        original_root_before = (original / "SKILL.md").read_text(encoding="utf-8")
        metadata = skill_lab._load_session(session["session_id"])
        root_metadata = next(item for item in metadata["skills"] if item["name"] == "root-skill")
        excluded = skill_lab._suite_skill_exclusions(metadata, root_metadata)
        updated = SKILL.replace("demo-skill", "root-skill").replace(
            "A small Skill", "An improved root Skill",
        )
        review_id = "66666666666666666666666666666666"
        self.finish_review(session["session_id"], working, review_id)
        metadata = skill_lab._load_session(session["session_id"])
        digest = skill_lab._tree_digest(working, exclude_paths=excluded)
        metadata["suite_reviews"] = {
            "root-skill": {"review_id": review_id, "review_digest": digest},
        }
        metadata["suite_optimizations"] = {
            root_skill["id"]: {
                "job_id": "root-optimizer",
                "status": "succeeded",
                "review_id": review_id,
                "base_digest": digest,
                "applied": False,
                "proposal": {
                    "summary": "Improve the root Skill.",
                    "changes": [{
                        "path": "SKILL.md",
                        "reason": "Clarify the root Skill.",
                        "content": updated,
                    }],
                    "checks_not_performed": [],
                },
            },
        }
        skill_lab._save_session(metadata)

        validation = skill_lab.apply_optimization(session["session_id"], root_skill["id"])

        self.assertEqual(validation["status"], "passed")
        self.assertEqual((working / "SKILL.md").read_text(encoding="utf-8"), updated)
        self.assertEqual((original / "SKILL.md").read_text(encoding="utf-8"), original_root_before)
        self.assertEqual(nested_file.read_text(encoding="utf-8"), nested_before)
        self.assertEqual(shared_file.read_text(encoding="utf-8"), shared_before)

    def test_apply_rejects_tampered_proposal_targeting_nested_skill(self):
        session = self.import_nested_optimizer_suite()
        metadata = skill_lab._load_session(session["session_id"])
        parent = next(item for item in metadata["skills"] if item["name"] == "parent")
        working = self.root / "skill-lab" / session["session_id"] / "working" / session["skill_name"]
        parent_root = working / "skills" / "parent"
        nested_file = parent_root / "nested" / "SKILL.md"
        nested_before = nested_file.read_text(encoding="utf-8")
        parent_before = (parent_root / "SKILL.md").read_text(encoding="utf-8")
        excluded = skill_lab._suite_skill_exclusions(metadata, parent)
        review_id = "77777777777777777777777777777777"
        self.finish_review(session["session_id"], parent_root, review_id)
        metadata = skill_lab._load_session(session["session_id"])
        digest = skill_lab._tree_digest(parent_root, exclude_paths=excluded)
        metadata["suite_reviews"] = {
            "parent": {"review_id": review_id, "review_digest": digest},
        }
        metadata["suite_optimizations"] = {
            skill_lab._suite_skill_id(parent): {
                "job_id": "tampered-optimizer",
                "status": "succeeded",
                "review_id": review_id,
                "base_digest": digest,
                "applied": False,
                "proposal": {
                    "summary": "Tampered cross-Skill proposal.",
                    "changes": [{
                        "path": "nested/SKILL.md",
                        "reason": "Must be rejected.",
                        "content": "tampered",
                    }],
                    "checks_not_performed": [],
                },
            },
        }
        skill_lab._save_session(metadata)

        with self.assertRaisesRegex(ValueError, "其他 Skill"):
            skill_lab.apply_optimization(session["session_id"], skill_lab._suite_skill_id(parent))
        self.assertEqual(nested_file.read_text(encoding="utf-8"), nested_before)
        self.assertEqual((parent_root / "SKILL.md").read_text(encoding="utf-8"), parent_before)

    def test_apply_rejects_tampered_proposal_creating_nested_skill(self):
        session = self.import_demo()
        session_id = session["session_id"]
        working = self.root / "skill-lab" / session_id / "working" / "demo-skill"
        review_id = "88888888888888888888888888888888"
        self.finish_review(session_id, working, review_id)
        digest = skill_lab._tree_digest(working)
        metadata = skill_lab._load_session(session_id)
        metadata["review_id"] = review_id
        metadata["review_digest"] = digest
        metadata["optimization"] = {
            "job_id": "tampered-new-skill",
            "status": "succeeded",
            "review_id": review_id,
            "base_digest": digest,
            "applied": False,
            "proposal": {
                "summary": "Attempt to add an unregistered Skill.",
                "changes": [{
                    "path": "new-skill/SKILL.md",
                    "reason": "This must be rejected at apply time too.",
                    "content": SKILL.replace("demo-skill", "new-skill"),
                }],
                "checks_not_performed": [],
            },
        }
        skill_lab._save_session(metadata)

        with self.assertRaisesRegex(ValueError, "不能创建新的 Skill 入口"):
            skill_lab.apply_optimization(session_id)

        self.assertFalse((working / "new-skill" / "SKILL.md").exists())
        self.assertEqual((working / "SKILL.md").read_text(encoding="utf-8"), SKILL)

    def test_delete_session_rejects_running_suite_optimizer(self):
        session = self.import_optimizer_suite()
        detail = skill_lab.get_session_detail(session["session_id"])
        selected = detail["suite_entries"][0]
        metadata = skill_lab._load_session(session["session_id"])
        metadata["suite_optimizations"] = {
            selected["id"]: {"job_id": "active", "status": "running"},
        }
        skill_lab._save_session(metadata)
        with self.assertRaisesRegex(ValueError, "Optimizer 正在运行"):
            skill_lab.delete_session(session["session_id"])

    def test_startup_recovers_interrupted_suite_optimizer_jobs(self):
        session = self.import_optimizer_suite()
        selected = skill_lab.get_session_detail(session["session_id"])["suite_entries"][0]
        metadata = skill_lab._load_session(session["session_id"])
        metadata["suite_optimizations"] = {
            selected["id"]: {"job_id": "interrupted", "status": "running"},
        }
        skill_lab._save_session(metadata)

        self.assertEqual(skill_lab.recover_interrupted_jobs(), 1)
        recovered = skill_lab._load_session(session["session_id"])
        optimizer = recovered["suite_optimizations"][selected["id"]]
        self.assertEqual(optimizer["status"], "failed")
        self.assertIn("重启", optimizer["error"])

    def test_suite_optimizer_controls_and_report_render(self):
        session = self.import_optimizer_suite()
        selected = next(
            item for item in skill_lab.get_session_detail(session["session_id"])["suite_entries"]
            if item["name"] == "wiki-query"
        )
        working = self.root / "skill-lab" / session["session_id"] / "working" / session["skill_name"]
        selected_root = working / "skills" / "wiki-query"
        review_id = "55555555555555555555555555555555"
        self.finish_review(session["session_id"], selected_root, review_id)
        metadata = skill_lab._load_session(session["session_id"])
        digest = skill_lab._tree_digest(selected_root)
        metadata["suite_reviews"] = {
            "wiki-query": {"review_id": review_id, "review_digest": digest},
        }
        metadata["suite_optimizations"] = {
            selected["id"]: {
                "job_id": "completed",
                "status": "succeeded",
                "review_id": review_id,
                "base_digest": digest,
                "applied": False,
                "proposal": {
                    "summary": "Clarify the selected Skill.",
                    "changes": [{
                        "path": "SKILL.md",
                        "reason": "Improve the description.",
                        "content": SKILL.replace("demo-skill", "wiki-query").replace("A small Skill", "A clearer Skill"),
                    }],
                    "checks_not_performed": [],
                },
            },
        }
        skill_lab._save_session(metadata)
        request = Request({
            "type": "http", "method": "GET",
            "path": f"/skill-lab/{session['session_id']}", "headers": [],
        })
        response = web.skill_lab_session_page(request, session["session_id"])
        rendered = response.body.decode("utf-8")
        self.assertIn("重新生成优化方案", rendered)
        self.assertIn("优化方案", rendered)
        self.assertIn("确认应用此 Skill 的修改", rendered)

    def test_suite_dashboard_marks_mixed_optimizer_results_partial(self):
        session = self.import_optimizer_suite()
        metadata = skill_lab._load_session(session["session_id"])
        first, second = metadata["skills"][:2]
        metadata["suite_optimizations"] = {
            skill_lab._suite_skill_id(first): {"status": "succeeded"},
            skill_lab._suite_skill_id(second): {"status": "failed"},
        }
        skill_lab._save_session(metadata)

        dashboard = skill_lab.get_dashboard()
        self.assertEqual(dashboard["sessions"][0]["optimization_status"], "partial")

        request = Request({
            "type": "http", "method": "GET", "path": "/skill-lab", "headers": [],
        })
        rendered = web.skill_lab_page(request).body.decode("utf-8")
        self.assertIn("部分完成", rendered)

    def test_skill_lab_routes_are_registered(self):
        paths = {route.path for route in web.app.routes}
        self.assertIn("/skill-lab", paths)
        self.assertIn("/skill-lab/import", paths)
        self.assertIn("/skill-lab/{session_id}/delete", paths)
        self.assertIn("/skill-lab/{session_id}/review", paths)
        self.assertIn("/skill-lab/{session_id}/optimize", paths)
        self.assertIn("/skill-lab/{session_id}/apply", paths)
        self.assertIn("/skill-lab/{session_id}/skills/{skill_id}/optimize", paths)
        self.assertIn("/skill-lab/{session_id}/skills/{skill_id}/apply", paths)
        self.assertIn("/skill-lab/{session_id}/export", paths)
        self.assertIn("/api/skill-lab/{session_id}", paths)


if __name__ == "__main__":
    unittest.main()
