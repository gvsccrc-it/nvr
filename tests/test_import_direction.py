"""Routers import the domain modules, not the other way round (#654).

``docs/architecture.md`` keeps domain logic out of the routers. Adding a camera lived in the cameras router and ``app.bulk_add`` imported
it back from there. This reads the source of ``app/``: a module outside ``app/api/`` that imports from ``app/api/`` must be listed here
with its reason, so the next one is a decision and not an accident."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "app"
IMPORTS_A_ROUTER = re.compile(r"^\s*(?:from\s+(?:app)?\.api\b|from\s+app\.api\b|import\s+app\.api\b)", re.MULTILINE)

ALLOWED = {
    "application.py": "Builds the web application: mounting the routers is its job.",
    "failover_listener.py": "Builds the failover link's own small application and mounts its one router.",
    # Two pieces of live-view state (who is watching, when a frame last went out) are kept in the live media router's module. Moving
    # that state out is its own piece of work on the live path, not done with #654.
    "prometheus.py": "Reads the live viewer counts for /metrics from the live media router's module.",
    "live_ready.py": "Marks a camera's live status fresh through the live media router's module.",
}


class ImportDirectionTests(unittest.TestCase):
    def test_only_the_listed_modules_outside_the_routers_import_from_them(self):
        found = sorted(path.relative_to(APP).as_posix() for path in APP.rglob("*.py")
                       if "api" not in path.relative_to(APP).parts[:1] and IMPORTS_A_ROUTER.search(path.read_text(encoding="utf-8")))
        self.assertEqual(found, sorted(ALLOWED), "A module outside app/api/ imports from a router. Move what it needs into a domain module (as app/camera_inventory.py "
                                                 "was), or list it in tests/test_import_direction.py with the reason.")

    def test_adding_a_camera_is_importable_without_any_router(self):
        source = (APP / "camera_inventory.py").read_text(encoding="utf-8")
        self.assertIsNone(IMPORTS_A_ROUTER.search(source))
        self.assertNotIn("APIRouter", source)
        for name in ("add_camera", "insert_camera", "camera_view", "claim_discovery_add", "give_up_discovery_add", "release_discovery_add", "CameraCreateRequest"):
            self.assertRegex(source, rf"\n(?:async def|def|class) {name}\b")


if __name__ == "__main__":
    unittest.main()
