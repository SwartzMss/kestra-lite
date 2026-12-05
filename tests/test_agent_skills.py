import hashlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from orchestrator import event_cli


class AgentSkillRegistryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.home = Path(self.temp_dir.name)
        self.skill_dir = self.home / ".trae" / "skills" / "demo-skill"
        self.skill_dir.mkdir(parents=True)
        self.skill_file = self.skill_dir / "SKILL.md"
        self.skill_file.write_text(
            "# Demo Skill\n\nUse the reference before writing.\n",
            encoding="utf-8",
        )
        # Compare against exact on-disk bytes; Windows text mode writes CRLF.
        self.markdown = self.skill_file.read_bytes().decode("utf-8-sig")
        (self.skill_dir / "references").mkdir()
        (self.skill_dir / "references" / "guide.md").write_text(
            "# Guide\n\nA local Skill resource.\n", encoding="utf-8"
        )
        digest = hashlib.sha256(self.skill_file.read_bytes()).hexdigest()
        self.manifest = [{
            "name": "demo-skill",
            "description": "A Skill used by registry tests.",
            "path": str(self.skill_file.resolve()),
            "sha256": digest,
        }]
        self.environment = patch.dict(
            "os.environ",
            {"KESTRA_ALLOWED_SKILLS": json.dumps(self.manifest)},
        )
        self.home_patch = patch.object(Path, "home", return_value=self.home)
        self.environment.start()
        self.home_patch.start()

    def tearDown(self):
        self.home_patch.stop()
        self.environment.stop()
        self.temp_dir.cleanup()

    def test_resolves_only_allowlisted_skill_and_verifies_snapshot(self):
        entry, path, markdown = event_cli._resolve_allowed_skill("demo-skill")
        self.assertEqual(entry["name"], "demo-skill")
        self.assertEqual(path, self.skill_file.resolve())
        self.assertEqual(markdown, self.markdown)
        with self.assertRaisesRegex(ValueError, "not allowed"):
            event_cli._resolve_allowed_skill("another-skill")

        self.skill_file.write_text("# Changed\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "changed after"):
            event_cli._resolve_allowed_skill("demo-skill")

    def test_reads_only_text_resources_inside_the_selected_skill(self):
        path, content = event_cli._read_skill_resource("demo-skill", "references/guide.md")
        self.assertEqual(path, (self.skill_dir / "references" / "guide.md").resolve())
        self.assertIn("A local Skill resource", content)
        for unsafe in ("../outside.md", "/etc/passwd", "C:/outside.txt", ""):
            with self.subTest(path=unsafe), self.assertRaises(ValueError):
                event_cli._read_skill_resource("demo-skill", unsafe)

    def test_skill_start_registers_the_call_and_returns_the_exact_skill_file(self):
        with patch.object(
            sys, "argv", ["event_cli", "skill-start", "--id", "call-1", "--name", "demo-skill"]
        ), patch.object(event_cli, "_post_event", return_value=0) as post:
            output = io.StringIO()
            with redirect_stdout(output):
                result = event_cli.main()
        self.assertEqual(result, 0)
        payload = post.call_args.args[0]
        self.assertEqual(payload["event"], "skill_started")
        self.assertEqual(payload["step_id"], "call-1")
        self.assertEqual(payload["name"], "demo-skill")
        self.assertEqual(payload["input"]["sha256"], self.manifest[0]["sha256"])
        self.assertIn("--- SKILL.md ---", output.getvalue())
        self.assertIn("# Demo Skill", output.getvalue())

    def test_skill_call_ids_have_a_bounded_safe_format(self):
        self.assertTrue(event_cli.SKILL_CALL_ID.fullmatch("architecture-review_2"))
        self.assertFalse(event_cli.SKILL_CALL_ID.fullmatch("../outside"))
        self.assertFalse(event_cli.SKILL_CALL_ID.fullmatch("x" * 81))


if __name__ == "__main__":
    unittest.main()
