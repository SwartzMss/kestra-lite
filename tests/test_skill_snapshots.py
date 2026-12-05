import tempfile
import unittest
from pathlib import Path

from orchestrator.skill_snapshots import create_skill_snapshot, verify_skill_snapshot


class SkillSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.skill = self.root / "installed" / "demo-skill"
        (self.skill / "scripts").mkdir(parents=True)
        (self.skill / "references").mkdir()
        (self.skill / "SKILL.md").write_text(
            "---\nname: demo-skill\ndescription: Demo\n---\n# Demo\n",
            encoding="utf-8",
        )
        (self.skill / "scripts" / "run.py").write_text("print('original')\n", encoding="utf-8")
        (self.skill / "references" / "guide.md").write_text("# Original guide\n", encoding="utf-8")
        self.source = {
            "name": "demo-skill",
            "description": "Demo",
            "path": str(self.skill / "SKILL.md"),
        }

    def tearDown(self):
        self.temp.cleanup()

    def test_snapshot_copies_scripts_and_references_and_survives_source_changes(self):
        snapshot = create_skill_snapshot(self.workspace, "agent-task", [self.source])
        entry = snapshot["skills"][0]
        snapshot_root = Path(entry["directory"])

        self.assertTrue((snapshot_root / "scripts" / "run.py").is_file())
        self.assertTrue((snapshot_root / "references" / "guide.md").is_file())
        self.assertEqual(entry["file_count"], 3)

        (self.skill / "SKILL.md").write_text("# changed source\n", encoding="utf-8")
        (self.skill / "scripts" / "run.py").write_text("print('changed')\n", encoding="utf-8")
        verified = verify_skill_snapshot(self.workspace, "agent-task", snapshot, ["demo-skill"])

        self.assertEqual(verified[0]["tree_sha256"], entry["tree_sha256"])
        self.assertIn("# Demo", (Path(verified[0]["directory"]) / "SKILL.md").read_text(encoding="utf-8"))
        self.assertIn("original", (snapshot_root / "scripts" / "run.py").read_text(encoding="utf-8"))

    def test_snapshot_verification_detects_resource_tampering(self):
        snapshot = create_skill_snapshot(self.workspace, "agent-task", [self.source])
        resource = Path(snapshot["skills"][0]["directory"]) / "references" / "guide.md"
        resource.write_text("# tampered\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "snapshot changed"):
            verify_skill_snapshot(self.workspace, "agent-task", snapshot, ["demo-skill"])

    def test_snapshot_rejects_symbolic_links(self):
        outside = self.root / "outside.txt"
        outside.write_text("outside", encoding="utf-8")
        link = self.skill / "references" / "outside.txt"
        try:
            link.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("Symbolic links are unavailable in this environment.")
        with self.assertRaisesRegex(ValueError, "link or special file"):
            create_skill_snapshot(self.workspace, "agent-task", [self.source])


if __name__ == "__main__":
    unittest.main()
