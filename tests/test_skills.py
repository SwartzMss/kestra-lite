import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from orchestrator.skills import SkillNotFound, list_skill_names, resolve_skill


class SkillDiscoveryTests(unittest.TestCase):
    def test_project_only_skill_is_excluded(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / ".trae" / "skills" / "project-only"
            project.mkdir(parents=True)
            (project / "SKILL.md").write_text("# Project", encoding="utf-8")
            home = Path(directory) / "user"
            with patch.object(Path, "cwd", return_value=Path(directory)):
                self.assertEqual(list_skill_names(home=home), [])
                with self.assertRaises(SkillNotFound):
                    resolve_skill("project-only", home=home)

    def test_resolves_global_trae_cn_skill(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace"
            home = Path(directory) / "home"
            skill_dir = home / ".trae-cn" / "skills" / "module-doc"
            workspace.mkdir()
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text("# Module Doc\n", encoding="utf-8")

            skill = resolve_skill("module-doc", home=home)

        self.assertEqual(skill["name"], "module-doc")
        self.assertNotIn("phases", skill)

    def test_missing_skill_reports_checked_locations(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace"
            home = Path(directory) / "home"
            workspace.mkdir()
            home.mkdir()
            with self.assertRaises(SkillNotFound) as error:
                resolve_skill("missing-skill", home=home)

        self.assertIn(str(Path(".trae", "skills", "missing-skill", "SKILL.md")), str(error.exception))


    def test_resolves_kestra_lite_input_output_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            skill_dir = home / ".trae" / "skills" / "research"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text(
                """---
name: research
description: collect sources
metadata:
  kestra_lite:
    inputs:
      - name: seed
        required: false
    outputs:
      - name: findings
        path: research/findings.json
---
# Research
""",
                encoding="utf-8",
            )
            skill = resolve_skill("research", home=home)

        self.assertEqual(skill["description"], "collect sources")
        self.assertEqual(skill["inputs"], [{"name": "seed", "required": False}])
        self.assertEqual(skill["outputs"], [{"name": "findings", "path": "research/findings.json"}])

    def test_resolves_bom_prefixed_skill_frontmatter(self):
        with tempfile.TemporaryDirectory() as directory:
            skill_dir = Path(directory) / ".trae" / "skills" / "bom-skill"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text(
                """---
name: bom-skill
metadata:
  kestra_lite:
    outputs:
      - name: result
        path: output/result.tar.gz
---
# BOM Skill
""",
                encoding="utf-8-sig",
            )
            skill = resolve_skill("bom-skill", home=directory)
        self.assertEqual(skill["outputs"], [
            {"name": "result", "path": "output/result.tar.gz"},
        ])

    def test_legacy_markdown_horizontal_rule_is_not_treated_as_frontmatter(self):
        with tempfile.TemporaryDirectory() as directory:
            skill_dir = Path(directory) / ".trae" / "skills" / "legacy-rule"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text("---\n\n# Legacy Skill\n", encoding="utf-8")
            skill = resolve_skill("legacy-rule", home=directory)
        self.assertEqual(skill["inputs"], [])
        self.assertEqual(skill["outputs"], [])

    def test_rejects_unterminated_frontmatter_instead_of_ignoring_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            skill_dir = Path(directory) / ".trae" / "skills" / "broken-frontmatter"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text(
                "---\nmetadata:\n  kestra_lite:\n    outputs:\n"
                "      - name: result\n        path: output/result.json\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "缺少结束分隔符"):
                resolve_skill("broken-frontmatter", home=directory)

    def test_legacy_skill_has_empty_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            skill_dir = Path(directory) / ".trae" / "skills" / "legacy"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text("# Legacy\n", encoding="utf-8")
            skill = resolve_skill("legacy", home=directory)
        self.assertEqual(skill["inputs"], [])
        self.assertEqual(skill["outputs"], [])

    def test_rejects_unsafe_output_paths_and_duplicate_contract_names(self):
        invalid_contracts = (
            """outputs:
      - name: result
        path: ../outside.md""",
            """outputs:
      - name: result
        path: .kestra/inputs/file.md""",
            """outputs:
      - name: result
        path: .. /outside.md""",
            """outputs:
      - name: result
        path: reports/CON.txt""",
            """outputs:
      - name: CON
        path: reports/result.json""",
            """outputs:
      - name: first
        path: reports/result.json
      - name: second
        path: REPORTS/RESULT.JSON""",
            """outputs:
      - name: first
        path: reports
      - name: second
        path: reports/result.json""",
            """inputs:
      - name: NUL""",
            """inputs:
      - name: seed
      - name: seed""",
            """inputs:
      - name: seed
      - name: Seed""",
        )
        for contract in invalid_contracts:
            with self.subTest(contract=contract), tempfile.TemporaryDirectory() as directory:
                skill_dir = Path(directory) / ".trae" / "skills" / "invalid"
                skill_dir.mkdir(parents=True)
                (skill_dir / "SKILL.md").write_text(
                    "---\nmetadata:\n  kestra_lite:\n    " + contract + "\n---\n",
                    encoding="utf-8",
                )
                with self.assertRaises(ValueError):
                    resolve_skill("invalid", home=directory)


if __name__ == "__main__":
    unittest.main()
