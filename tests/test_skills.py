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


if __name__ == "__main__":
    unittest.main()
