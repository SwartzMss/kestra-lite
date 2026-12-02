import tempfile
import unittest
from pathlib import Path

from orchestrator.skills import SkillNotFound, resolve_skill


class SkillDiscoveryTests(unittest.TestCase):
    def test_resolves_project_skill_without_parsing_phases(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace"
            home = Path(directory) / "home"
            skill_dir = workspace / ".trae" / "skills" / "lp-component-docs"
            skill_dir.mkdir(parents=True)
            home.mkdir()
            (skill_dir / "SKILL.md").write_text(
                """---
name: lp-component-docs
description: Component documentation workflow
---

# Component Docs

## Kestra Lite Workflow

~~~json
{
  "phases": [
    {
      "id": "collect",
      "name": "收集",
      "confirm_after": true,
      "confirmation_message": "请确认收集结果。"
    },
    {"id": "write", "name": "写作"},
    {"id": "output", "name": "输出"}
  ]
}
~~~
""",
                encoding="utf-8",
            )

            skill = resolve_skill(workspace, "lp-component-docs", home=home)

        self.assertEqual(Path(skill["path"]).name, "SKILL.md")
        self.assertNotIn("phases", skill)

    def test_resolves_global_trae_cn_skill(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace"
            home = Path(directory) / "home"
            skill_dir = home / ".trae-cn" / "skills" / "module-doc"
            workspace.mkdir()
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text("# Module Doc\n", encoding="utf-8")

            skill = resolve_skill(workspace, "module-doc", home=home)

        self.assertEqual(skill["name"], "module-doc")
        self.assertNotIn("phases", skill)

    def test_missing_skill_reports_checked_locations(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace"
            home = Path(directory) / "home"
            workspace.mkdir()
            home.mkdir()
            with self.assertRaises(SkillNotFound) as error:
                resolve_skill(workspace, "missing-skill", home=home)

        self.assertIn(str(Path(".trae", "skills", "missing-skill", "SKILL.md")), str(error.exception))


if __name__ == "__main__":
    unittest.main()
