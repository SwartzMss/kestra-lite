from pathlib import Path
import unittest

import orchestrator
from orchestrator.api.web import UI_DIR, app
from orchestrator.worker import main as worker_main


class ProjectLayoutTests(unittest.TestCase):
    def test_python_package_is_orchestrator(self):
        self.assertEqual(Path(orchestrator.__file__).parent.name, "orchestrator")
        self.assertEqual(orchestrator.__version__, "0.1.0")

    def test_ui_assets_are_available(self):
        self.assertTrue((UI_DIR / "templates" / "base.html").is_file())
        self.assertTrue((UI_DIR / "templates" / "index.html").is_file())
        self.assertTrue((UI_DIR / "templates" / "detail.html").is_file())
        self.assertTrue((UI_DIR / "static" / "style.css").is_file())

    def test_web_routes_are_registered(self):
        paths = {route.path for route in app.routes}
        expected = {
            "/", "/runs", "/runs/{run_id}", "/runs/{run_id}/review",
            "/runs/{run_id}/retry", "/runs/{run_id}/approved.md",
        }
        self.assertTrue(expected.issubset(paths))

    def test_worker_entrypoint_is_importable(self):
        self.assertTrue(callable(worker_main))


if __name__ == "__main__":
    unittest.main()
