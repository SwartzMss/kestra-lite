from pathlib import Path
import unittest

import orchestrator
from orchestrator.api.web import UI_DIR
from orchestrator.worker import main as worker_main


class ProjectLayoutTests(unittest.TestCase):
    def test_python_package_is_orchestrator(self):
        self.assertEqual(Path(orchestrator.__file__).parent.name, "orchestrator")

    def test_workbench_assets_are_available(self):
        for path in (
            "templates/base.html",
            "templates/index.html",
            "templates/detail.html",
            "templates/workflows.html",
            "static/style.css",
            "static/workflow-builder.js",
        ):
            self.assertTrue((UI_DIR / path).is_file(), path)

    def test_worker_entrypoint_is_importable(self):
        self.assertTrue(callable(worker_main))


if __name__ == "__main__":
    unittest.main()
