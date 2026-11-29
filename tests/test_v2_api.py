import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from main import app
from storage.documents import MEMORY_POLICY, DocumentStore, MemoryBackend
from tests.test_product_regression import SAMPLE_BLUEPRINT
from tests.v2_fixtures import world_spec_data


def v1_bundle(conditions=None) -> dict:
    blueprint = json.loads(json.dumps(SAMPLE_BLUEPRINT))
    blueprint["dialogue_system"]["nodes"]["root"]["options"][0]["required_conditions"] = conditions or {}
    return {"blueprint": blueprint}


class V2ApiTests(unittest.TestCase):
    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.use(DocumentStore(Path(tmpdir.name)))
        self.client = TestClient(app)
        self.other = TestClient(app)

    def use(self, store):
        store_patch = patch.object(app.state, "v2_store", store)
        store_patch.start()
        self.addCleanup(store_patch.stop)

    def create_project(self) -> str:
        response = self.client.post("/api/v2/projects", json={"name": "town", "world_spec": world_spec_data()})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["project_id"]

    def imported(self, conditions=None):
        pid = self.create_project()
        response = self.client.post(f"/api/v2/projects/{pid}/imports", json=v1_bundle(conditions))
        self.assertEqual(response.status_code, 201, response.text)
        return pid, response.json()

    def test_another_session_gets_404_everywhere(self):
        pid, imported = self.imported()
        base = f"/api/v2/projects/{pid}"
        npc = f"{base}/npcs/{imported['npc_id']}"
        for method, path in (
            ("get", base), ("delete", base), ("get", f"{base}/npcs"), ("get", npc), ("delete", npc),
            ("get", f"{npc}/revisions"), ("get", f"{npc}/revisions/r1"), ("get", f"{base}/bundle"),
        ):
            with self.subTest(method=method, path=path):
                self.assertEqual(getattr(self.other, method)(path).status_code, 404)
        put = self.other.put(
            f"{base}/world-spec", json={**world_spec_data(), "project_id": pid}, headers={"If-Match": "r1"}
        )
        self.assertEqual(put.status_code, 404)
        self.assertEqual(self.other.post(f"{base}/imports", json=v1_bundle()).status_code, 404)
        self.assertEqual(self.other.get("/api/v2/projects").json(), {"projects": []})
        response = self.client.get(npc)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["cache-control"])

    def test_world_spec_needs_the_latest_revision_and_import_does_not_break_other_npcs(self):
        pid, first = self.imported()
        self.assertTrue(first["world_spec_changed"])
        again = self.client.post(f"/api/v2/projects/{pid}/imports?npc_id=second", json=v1_bundle({"gold": 1}))
        self.assertEqual(again.status_code, 201, again.text)
        others = {item["npc_id"]: item for item in again.json()["revalidated"]}
        self.assertEqual(others[first["npc_id"]]["issue_count"], 0)
        spec = self.client.get(f"/api/v2/projects/{pid}").json()
        url = f"/api/v2/projects/{pid}/world-spec"
        self.assertEqual(self.client.put(url, json=spec["world_spec"]).status_code, 428)
        stale = self.client.put(url, json=spec["world_spec"], headers={"If-Match": "r1"})
        self.assertEqual(stale.status_code, 412)
        self.assertEqual(stale.json()["detail"]["latest_revision_id"], spec["world_spec_revision"])
        current = self.client.put(
            url, json=spec["world_spec"], headers={"If-Match": f'"{spec["world_spec_revision"]}"'}
        )
        self.assertEqual(current.status_code, 200, current.text)
        self.assertEqual(len(current.json()["npcs"]), 2)

    def test_import_losses_survive_a_bundle_round_trip(self):
        pid, imported = self.imported({"items": ["key"]})
        bundle = self.client.get(f"/api/v2/projects/{pid}/bundle")
        self.assertEqual(bundle.status_code, 200)
        self.assertIn("attachment", bundle.headers["content-disposition"])
        self.assertEqual(self.client.delete(f"/api/v2/projects/{pid}").status_code, 204)
        restored = self.client.post(f"/api/v2/projects/{pid}/imports", json=bundle.json())
        self.assertEqual(restored.status_code, 201, restored.text)
        npc = self.client.get(f"/api/v2/projects/{pid}/npcs/{imported['npc_id']}").json()
        self.assertEqual(len(npc["import_losses"]), 1)
        self.assertEqual(npc["validation"]["production_readiness"], "NEEDS_REVIEW")
        self.assertEqual(self.client.post(f"/api/v2/projects/{pid}/imports", json=bundle.json()).status_code, 409)

    def test_limits_return_409_and_413(self):
        self.use(DocumentStore(backend=MemoryBackend()))
        for _ in range(MEMORY_POLICY.max_projects):
            self.create_project()
        response = self.client.post("/api/v2/projects", json={"name": "x", "world_spec": world_spec_data()})
        self.assertEqual(response.status_code, 409)
        self.assertIn("Delete a project", response.json()["detail"])
        self.assertEqual(self.client.get("/api/v1/health").json()["v2_storage"], "memory")
        headers = {"Content-Type": "application/json"}
        big = b" " * (2 * 1024 * 1024 + 1)
        self.assertEqual(self.client.post("/api/v2/validate", content=big, headers=headers).status_code, 413)
        self.assertEqual(self.client.post("/api/v2/projects", content=b" " * 70_000, headers=headers).status_code, 413)
        chunked = self.client.post("/api/v2/projects", content=iter([b" " * 70_000]), headers=headers)
        self.assertEqual(chunked.status_code, 413)
        # /validate accepts more than the general 64KB limit.
        self.assertNotEqual(
            self.client.post("/api/v2/validate", content=b" " * 100_000, headers=headers).status_code, 413
        )

    def test_bad_input_never_returns_500(self):
        ok = self.client.post("/api/v2/validate", json={"world_spec": {}, "npc_document": None})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["production_readiness"], "FAILED")
        pid = self.create_project()
        headers = {"Content-Type": "application/json"}
        surrogate = b"\\ud800"
        bodies = (
            b"[1]", b'"x"', b"{",
            b'{"' + surrogate + b'": 1}',
            b'{"world_spec": "' + surrogate + b'", "name": "' + surrogate + b'"}',
        )
        for path in ("/api/v2/validate", "/api/v2/projects", f"/api/v2/projects/{pid}/imports"):
            for body in bodies:
                with self.subTest(path=path, body=body):
                    self.assertLess(self.client.post(path, content=body, headers=headers).status_code, 500)


if __name__ == "__main__":
    unittest.main()
