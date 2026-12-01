import tempfile
import unittest
from pathlib import Path

from orchestrator.skills import SkillNotFound, parse_skill_phases, resolve_skill


class SkillDiscoveryTests(unittest.TestCase):
    def test_resolves_project_trae_skill_and_parses_explicit_phases(self):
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
        self.assertEqual([phase["name"] for phase in skill["phases"]], ["收集", "写作", "输出"])
        self.assertTrue(skill["phases"][0]["confirm_after"])
        self.assertEqual(skill["phases"][0]["confirmation_message"], "请确认收集结果。")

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
        self.assertEqual(skill["phases"], [])

    def test_infers_phase_headings_and_confirmation_language(self):
        phases = parse_skill_phases(
            """# Component Docs

## 阶段一：收集
扫描源文件并整理输入。收集完成后等待用户确认。

## 阶段二：写作
生成文档草稿。

### Phase 3 — Output
输出最终文档。
"""
        )

        self.assertEqual([phase["id"] for phase in phases], ["phase-1", "phase-2", "phase-3"])
        self.assertEqual([phase["name"] for phase in phases], ["收集", "写作", "Output"])
        self.assertTrue(phases[0]["confirm_after"])
        self.assertFalse(phases[1]["confirm_after"])

    def test_inferred_phases_stop_at_regular_headings_and_ignore_fenced_headings(self):
        phases = parse_skill_phases(
            """## Phase 1: Analyze
Read the input.

~~~markdown
## Kestra Lite Workflow
## Phase 9: Example
~~~

## Publishing
Wait for human approval.

### Phase 2: Summarize
Write the summary.
"""
        )
        self.assertEqual([phase["id"] for phase in phases], ["phase-1", "phase-2"])
        self.assertFalse(phases[0]["confirm_after"])

    def test_rejects_duplicate_phase_ids(self):
        with self.assertRaisesRegex(ValueError, "Duplicate Skill phase id"):
            parse_skill_phases(
                """## Kestra Lite Workflow

~~~json
{"phases":[{"id":"collect","name":"收集"},{"id":"collect","name":"重复"}]}
~~~
"""
            )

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
