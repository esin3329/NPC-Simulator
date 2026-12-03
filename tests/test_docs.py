"""The quick start in README.md has to keep working.

It imports docs/samples/v1-bundle-sample.json and exports a zip, and it tells the reader which
package address to install. These tests run those steps, so that the sample and the address
cannot drift away from the code unnoticed.
"""

import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from api_limits import V2Limits
from main import app
from storage.documents import DocumentStore


ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "docs" / "samples" / "v1-bundle-sample.json"
# What the dashboard puts in the "create a project" form.
DEFAULT_WORLD_SPEC = {"states": ["Idle", "Guarded", "Trusting"], "variables": [], "factions": [], "actions": []}


def read(*parts: str) -> str:
    return ROOT.joinpath(*parts).read_text(encoding="utf-8")


class QuickStartTests(unittest.TestCase):
    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        for name, value in (("v2_store", DocumentStore(Path(tmpdir.name))), ("v2_limits", V2Limits())):
            patcher = patch.object(app.state, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def export_sample(self) -> tuple[str, bytes]:
        created = self.client.post("/api/v2/projects", json={"name": "Quickstart", "world_spec": DEFAULT_WORLD_SPEC})
        self.assertEqual(created.status_code, 201, created.text)
        project_id = created.json()["project_id"]

        bundle = json.loads(SAMPLE.read_text(encoding="utf-8"))
        imported = self.client.post(f"/api/v2/projects/{project_id}/imports", json=bundle)
        self.assertEqual(imported.status_code, 201, imported.text)
        self.assertEqual(imported.json()["validation"]["production_readiness"], "READY")

        exported = self.client.get(f"/api/v2/projects/{project_id}/exports/unity.zip")
        self.assertEqual(exported.status_code, 200, exported.text)
        return project_id, exported.content

    def test_sample_bundle_imports_as_ready_and_exports_a_zip_for_unity(self):
        project_id, content = self.export_sample()

        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            names = set(archive.namelist())
            base = f"Assets/NpcSim/{project_id}/"
            self.assertTrue(
                {
                    f"{base}WorldSpec.npcworld.json",
                    f"{base}Npcs/archive_memory_keeper.npc.json",
                    f"{base}npcsim-manifest.json",
                    f"{base}Reports/validation-report.json",
                }
                <= names,
                sorted(names),
            )
            # Nothing at the root of the zip: it is unpacked into the user's Unity project.
            self.assertTrue(all(name.startswith("Assets/") or name.startswith("Packages/") for name in names))
            manifest = json.loads(archive.read(f"{base}npcsim-manifest.json"))

        self.assertEqual([npc["readiness"] for npc in manifest["npcs"]], ["READY"])
        self.assertEqual(manifest["skipped"], [])

    def test_readmes_name_the_package_address_the_export_manifest_uses(self):
        _, content = self.export_sample()
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            manifest_name = next(name for name in archive.namelist() if name.endswith("npcsim-manifest.json"))
            git_url = json.loads(archive.read(manifest_name))["runtime"]["git_url"]

        self.assertRegex(git_url, r"^https://github\.com/[\w.-]+/[\w.-]+\.git\?path=/unity/com\.npcsim\.runtime#runtime-v\d+\.\d+\.\d+$")
        package = json.loads(read("unity", "com.npcsim.runtime", "package.json"))
        self.assertTrue(git_url.endswith(f"#runtime-v{package['version']}"), (git_url, package["version"]))
        for path in (("README.md",), ("unity", "com.npcsim.runtime", "README.md")):
            with self.subTest(file=path[-1]):
                self.assertIn(git_url, read(*path))

if __name__ == "__main__":
    unittest.main()
