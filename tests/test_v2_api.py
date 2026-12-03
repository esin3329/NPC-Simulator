import asyncio
import json
import os
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from google.genai import errors as genai_errors

from api_limits import V2Limits
from api_v2 import create_store
from agents.generate import Generation, GenerationFailed
from main import app
from npcdoc.models import NpcDocument
from orchestrator import GENERATION_FAILED_MESSAGE, Orchestrator, public_error_message
from pipeline_v2 import ALREADY_EXISTS_MESSAGE, create_v2_jobs
from storage.documents import (
    AlreadyExistsError,
    FILE_POLICY,
    MEMORY_POLICY,
    DocumentStore,
    MemoryBackend,
    StorageBusyError,
    StoragePolicy,
)
from validation import report as validation_report
from validation import validate_npc
from tests.test_product_regression import SAMPLE_BLUEPRINT
from tests.v2_fixtures import npc_data, world_spec_data


def v1_bundle(conditions=None) -> dict:
    blueprint = json.loads(json.dumps(SAMPLE_BLUEPRINT))
    blueprint["dialogue_system"]["nodes"]["root"]["options"][0]["required_conditions"] = conditions or {}
    return {"blueprint": blueprint}


def unnamed_spec() -> dict:
    """The fixture WorldSpec without a project_id, so that the server names the project."""
    spec = world_spec_data()
    del spec["project_id"]
    return spec


class V2ApiTestCase(unittest.TestCase):
    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.use(DocumentStore(Path(tmpdir.name)))
        self.use_limits(V2Limits())
        self.client = TestClient(app)
        self.other = TestClient(app)

    def use(self, store):
        store_patch = patch.object(app.state, "v2_store", store)
        store_patch.start()
        self.addCleanup(store_patch.stop)

    def use_limits(self, limits):
        limits_patch = patch.object(app.state, "v2_limits", limits)
        limits_patch.start()
        self.addCleanup(limits_patch.stop)
        return limits

    def create_project(self) -> str:
        response = self.client.post("/api/v2/projects", json={"name": "town", "world_spec": unnamed_spec()})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["project_id"]

    def imported(self, conditions=None):
        pid = self.create_project()
        response = self.client.post(f"/api/v2/projects/{pid}/imports", json=v1_bundle(conditions))
        self.assertEqual(response.status_code, 201, response.text)
        return pid, response.json()


class V2ApiTests(V2ApiTestCase):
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

    def create_named(self, project_id, name="town", client=None):
        spec = {**world_spec_data(), "project_id": project_id}
        return (client or self.client).post("/api/v2/projects", json={"name": name, "world_spec": spec})

    def test_a_chosen_project_id_is_kept_and_without_one_the_server_names_it(self):
        chosen = self.create_named("My_Town_01")

        self.assertEqual(chosen.status_code, 201, chosen.text)
        self.assertEqual(chosen.json()["project_id"], "My_Town_01")
        self.assertEqual(chosen.json()["world_spec"]["project_id"], "My_Town_01")
        self.assertEqual(self.client.get("/api/v2/projects/My_Town_01").status_code, 200)
        self.assertRegex(self.create_project(), r"^prj_[0-9a-f]{16}$")
        self.assertEqual(self.create_named("p" * 48).json()["project_id"], "p" * 48)

    def test_a_chosen_project_id_that_breaks_the_rules_is_422_and_creates_nothing(self):
        for bad in ("con", "COM1", "p" * 49, "bad-id", "../up", "town\n", "", None, 7):
            with self.subTest(project_id=bad):
                response = self.create_named(bad)
                self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.client.get("/api/v2/projects").json(), {"projects": []})

    def test_a_taken_project_id_is_409_and_leaves_the_project_alone(self):
        self.assertEqual(self.create_named("town_a", "first").status_code, 201)

        again = self.create_named("town_a", "second")

        self.assertEqual(again.status_code, 409, again.text)
        self.assertEqual(again.json()["detail"], "project 'town_a' already exists")
        kept = self.client.get("/api/v2/projects/town_a").json()
        self.assertEqual((kept["name"], kept["world_spec_revision"]), ("first", "r1"))
        # Ids are per session: another one may use the same id.
        self.assertEqual(self.create_named("town_a", "theirs", self.other).status_code, 201)

    def stores(self):
        with tempfile.TemporaryDirectory() as directory:
            yield "file", DocumentStore(Path(directory))
        yield "memory", DocumentStore(backend=MemoryBackend())

    def project_ids(self, client=None):
        listed = (client or self.client).get("/api/v2/projects").json()["projects"]
        return sorted(item["project_id"] for item in listed)

    def test_creating_an_id_that_differs_only_in_case_is_422_and_names_the_existing_one(self):
        for mode, store in self.stores():
            with self.subTest(mode=mode):
                self.use(store)
                # Longer than the plain directory names, which are stored hashed.
                long_id = "Long_" + "a" * 40
                for existing in ("Town", long_id):
                    self.assertEqual(self.create_named(existing).status_code, 201)

                for existing, clash in (("Town", "town"), ("Town", "TOWN"), (long_id, long_id.lower())):
                    response = self.create_named(clash)
                    self.assertEqual(response.status_code, 422, response.text)
                    self.assertIn(f"differs from '{existing}' only in letter case", response.json()["detail"])

                self.assertEqual(self.project_ids(), sorted(["Town", long_id]))
                # Another owner has their own folder names.
                self.assertEqual(self.create_named("town", client=self.other).status_code, 201)
                # Once the project is gone, its other spellings are free again.
                self.client.delete("/api/v2/projects/Town")
                self.assertEqual(self.create_named("town").status_code, 201)

    def test_in_file_mode_guard_after_Guard_is_422_and_stores_nothing(self):
        # On a case-insensitive file system two such folders could be one and the same.
        with tempfile.TemporaryDirectory() as directory:
            self.use(DocumentStore(Path(directory)))
            self.assertEqual(self.create_named("Guard", "first").status_code, 201)

            response = self.create_named("guard", "second")

            self.assertEqual(response.status_code, 422, response.text)
            self.assertIn("differs from 'Guard' only in letter case", response.json()["detail"])
            stored = sorted(path.name for path in Path(directory).glob("*/projects/*"))
            self.assertEqual(len(stored), 1, stored)
            self.assertEqual(self.client.get("/api/v2/projects/Guard").json()["name"], "first")

    def test_restoring_into_an_id_that_differs_only_in_case_is_422(self):
        for mode, store in self.stores():
            with self.subTest(mode=mode):
                self.use(store)
                self.assertEqual(self.create_named("Town").status_code, 201)
                bundle = self.client.get("/api/v2/projects/Town/bundle").json()

                response = self.client.post("/api/v2/projects/town/imports", json=bundle)

                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn("differs from 'Town' only in letter case", response.json()["detail"])
                self.assertEqual(self.project_ids(), ["Town"])
                other = self.other.post("/api/v2/projects/town/imports", json=bundle)
                self.assertEqual(other.status_code, 201, other.text)

    def test_unity_export_refuses_projects_already_stored_with_ids_differing_only_in_case(self):
        for mode, store in self.stores():
            with self.subTest(mode=mode):
                self.use(store)
                # Data saved before creation refused such ids.
                with patch.object(DocumentStore, "_case_variants", return_value=[]):
                    for project_id in ("Town", "town", "village"):
                        self.assertEqual(self.create_named(project_id).status_code, 201)

                for project_id, twin in (("Town", "town"), ("town", "Town")):
                    response = self.client.get(f"/api/v2/projects/{project_id}/exports/unity.zip")
                    self.assertEqual(response.status_code, 409, response.text)
                    self.assertIn(f"your project '{twin}' differ only in letter case", response.json()["detail"])
                    # The way out stays open: the bundle can be downloaded and restored elsewhere.
                    bundle = self.client.get(f"/api/v2/projects/{project_id}/bundle")
                    self.assertEqual(bundle.status_code, 200)
                moved = self.client.post("/api/v2/projects/town_2/imports", json=bundle.json())
                self.assertEqual(moved.status_code, 201, moved.text)
                self.client.delete("/api/v2/projects/town")
                for project_id in ("Town", "town_2", "village"):
                    export = self.client.get(f"/api/v2/projects/{project_id}/exports/unity.zip")
                    self.assertEqual(export.status_code, 200, export.text)

    def test_only_the_create_route_413_says_how_to_send_a_large_world_spec(self):
        headers = {"Content-Type": "application/json"}
        guidance = "큰 World Spec은 생성 후 PUT world-spec(2MB)으로 넣으세요."
        for body in (b" " * 70_000, iter([b" " * 70_000])):  # declared and chunked lengths
            response = self.client.post("/api/v2/projects", content=body, headers=headers)
            self.assertEqual(response.status_code, 413, response.text)
            self.assertIn(guidance, response.json()["detail"])
            self.assertIn("65536-byte limit", response.json()["detail"])
        elsewhere = self.client.post("/api/v2/validate", content=b" " * (2 * 1024 * 1024 + 1), headers=headers)
        self.assertEqual(elsewhere.status_code, 413)
        self.assertNotIn("World Spec", elsewhere.json()["detail"])

    def test_creating_with_a_chosen_id_does_not_use_the_import_limit(self):
        self.use_limits(V2Limits({"imports": 1}))
        for number in range(3):
            self.assertEqual(self.create_named(f"town_{number}").status_code, 201)

    def test_npc_list_takes_readiness_from_the_cache_and_never_validates(self):
        pid, imported = self.imported({"items": ["key"]})
        url = f"/api/v2/projects/{pid}/npcs"
        detail_url = f"{url}/{imported['npc_id']}"

        def listed():
            forbidden = AssertionError("the list must not validate")
            with patch("validation.report.validate_npc", side_effect=forbidden), patch(
                "api_v2.validate_npc", side_effect=forbidden
            ):
                response = self.client.get(url)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()["npcs"][0]

        first = listed()
        detail = self.client.get(detail_url).json()
        # The import loss caps the cached READY report, as in the detail.
        self.assertEqual(first["readiness"], "NEEDS_REVIEW")
        self.assertEqual(first["readiness"], detail["validation"]["production_readiness"])
        self.assertEqual(first["import_loss_count"], 1)
        self.assertEqual(first["latest_revision_at"], detail["created_at"])

        current = self.client.get(f"/api/v2/projects/{pid}").json()
        self.client.put(
            f"/api/v2/projects/{pid}/world-spec", json=current["world_spec"],
            headers={"If-Match": f'"{current["world_spec_revision"]}"'},
        )
        self.assertIsNone(listed()["readiness"])  # not computed against the new WorldSpec yet

        self.client.get(detail_url)
        self.assertEqual(listed()["readiness"], "NEEDS_REVIEW")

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

    def test_delete_responses_name_what_was_removed(self):
        pid, imported = self.imported()
        npc_id = imported["npc_id"]

        npc_deleted = self.client.delete(f"/api/v2/projects/{pid}/npcs/{npc_id}").json()
        self.client.post(f"/api/v2/projects/{pid}/imports", json=v1_bundle())
        project_deleted = self.client.delete(f"/api/v2/projects/{pid}").json()

        self.assertEqual(npc_deleted["deleted"], {"project_id": pid, "npc_id": npc_id, "revisions": 1})
        # The WorldSpec was revised once by the first import, plus one NPC revision.
        self.assertEqual(project_deleted["deleted"], {"project_id": pid, "revisions": 3})
        for body in (npc_deleted, project_deleted):
            self.assertEqual(set(body), {"deleted", "irreversible", "message"})
            self.assertTrue(body["irreversible"])

    def test_names_that_cannot_be_files_are_422_and_long_ids_are_shortened_on_restore(self):
        pid, imported = self.imported()
        url = f"/api/v2/projects/{pid}/imports"
        for bad in ("con", imported["npc_id"].upper()):
            response = self.client.post(f"{url}?npc_id={bad}", json=v1_bundle())
            self.assertEqual(response.status_code, 422, (bad, response.text))
        bundle = self.client.get(f"/api/v2/projects/{pid}/bundle").json()
        self.assertEqual(self.client.post("/api/v2/projects/aux/imports", json=bundle).status_code, 422)
        bundle["npcs"][0]["document"]["npc_id"] = "n" * 100

        restored = self.client.post(f"/api/v2/projects/{'q' * 60}/imports", json=bundle)

        self.assertEqual(restored.status_code, 201, restored.text)
        body = restored.json()
        project_id, npc_id = body["project"]["project_id"], body["npcs"][0]["npc_id"]
        self.assertEqual((len(project_id), len(npc_id)), (48, 64))
        self.assertEqual(len(body["warnings"]), 2)
        self.assertEqual(self.client.get(f"/api/v2/projects/{project_id}/npcs/{npc_id}").status_code, 200)

    def test_if_match_uses_strong_comparison_lists_and_wildcard(self):
        pid = self.create_project()
        url = f"/api/v2/projects/{pid}/world-spec"
        spec = self.client.get(f"/api/v2/projects/{pid}").json()["world_spec"]

        def put(value):
            return self.client.put(url, json=spec, headers={"If-Match": value}).status_code

        self.assertEqual(put('W/"r1"'), 412)
        self.assertEqual(put('"r7", W/"r1"'), 412)
        self.assertEqual(put('"r7", "r1"'), 200)  # now r2
        self.assertEqual(put("*"), 200)  # now r3
        self.assertEqual(put("r3"), 200)
        missing = self.client.put(
            "/api/v2/projects/prj_none/world-spec", json={**spec, "project_id": "prj_none"}, headers={"If-Match": "*"}
        )
        self.assertEqual(missing.status_code, 404)

    def test_restoring_over_an_existing_project_needs_if_match(self):
        pid = self.create_project()
        spec = self.client.get(f"/api/v2/projects/{pid}").json()["world_spec"]
        bundle = {"bundle_type": "npcsim.project", "schema_version": "2.0", "project_name": "replacement",
                  "world_spec": {**spec, "states": ["Idle"]}, "npcs": []}
        url = f"/api/v2/projects/{pid}/imports"

        self.assertEqual(self.client.post(url, json=bundle).status_code, 428)
        for stale in ('"r9"', 'W/"r1"'):
            response = self.client.post(url, json=bundle, headers={"If-Match": stale})
            self.assertEqual(response.status_code, 412, stale)
            self.assertEqual(response.json()["detail"]["latest_revision_id"], "r1")
        unchanged = self.client.get(f"/api/v2/projects/{pid}").json()
        self.assertEqual((unchanged["name"], unchanged["world_spec"]), ("town", spec))

        self.assertEqual(self.client.post(url, json=bundle, headers={"If-Match": '"r1"'}).status_code, 201)
        self.assertEqual(self.client.get(f"/api/v2/projects/{pid}").json()["name"], "replacement")
        # A new project id needs no header.
        self.assertEqual(self.client.post("/api/v2/projects/prj_fresh/imports", json=bundle).status_code, 201)

    def test_import_losses_survive_a_bundle_round_trip(self):
        pid, imported = self.imported({"items": ["key"]})
        bundle = self.client.get(f"/api/v2/projects/{pid}/bundle")
        self.assertEqual(bundle.status_code, 200)
        self.assertIn("attachment", bundle.headers["content-disposition"])
        deleted = self.client.delete(f"/api/v2/projects/{pid}")
        self.assertEqual(deleted.status_code, 200)
        self.assertTrue(deleted.json()["irreversible"])
        self.assertIn("되돌릴 수 없습니다", deleted.json()["message"])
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
        response = self.client.post("/api/v2/projects", json={"name": "x", "world_spec": unnamed_spec()})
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

    def test_validate_survives_surrogates_in_any_field(self):
        surrogate = chr(0xD800)
        for place in ("state", "faction", "tag", "field_name", "node_text"):
            spec, document = world_spec_data(), npc_data()
            if place == "state":
                spec["states"].append(surrogate)
            elif place == "faction":
                spec["factions"].append(surrogate)
            elif place == "tag":
                document["profile"]["personality_tags"] = [surrogate]
            elif place == "field_name":
                document[surrogate] = 1
            else:
                document["nodes"][0]["text"] = surrogate
            with self.subTest(place=place):
                response = self.client.post(
                    "/api/v2/validate",
                    content=json.dumps({"world_spec": spec, "npc_document": document}),
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["production_readiness"], "FAILED")

    def assert_masked_500(self, send, *secrets):
        with self.assertLogs("npc_simulator", level="ERROR") as logs:
            response = send()
        self.assertEqual(response.status_code, 500, response.text)
        self.assertEqual(response.json(), {"detail": "Unexpected server error."})
        logged = "\n".join(logs.output)
        self.assertIn("Traceback", logged)
        self.assertIn("[REDACTED]", logged)
        for secret in secrets:
            self.assertNotIn(secret, logged)

    def test_unexpected_errors_are_generic_500s_with_keys_masked_in_logs(self):
        pid = self.create_project()
        body_key, env_key = "uploaded-client-key-123", "server-env-key-4567890"
        google_key = "AIza" + "x" * 35
        failure = RuntimeError(f"boom {body_key} {env_key} {google_key}")
        bundle = {**v1_bundle(), "input": {"client_api_key": body_key}}
        calls = {
            "convert": ("api_v2.convert_v1", lambda: self.client.post(f"/api/v2/projects/{pid}/imports", json=bundle)),
            "validate": ("api_v2.validate_npc", lambda: self.client.post(
                "/api/v2/validate", json={"world_spec": {}, "npc_document": bundle})),
            "list": ("api_v2._project_summary", lambda: self.client.get("/api/v2/projects")),
        }
        for label, (target, send) in calls.items():
            with self.subTest(label=label), patch.dict(os.environ, {"GEMINI_API_KEY": env_key}), patch(
                target, side_effect=failure
            ):
                # A GET has no body to take keys from, so only server and Google keys are known.
                secrets = (env_key, google_key) if label == "list" else (body_key, env_key, google_key)
                self.assert_masked_500(send, *secrets)

    def test_an_internal_value_error_is_not_shown_to_the_client(self):
        with patch("api_v2.validate_npc", side_effect=ValueError("internal detail /srv/path")), self.assertLogs(
            "npc_simulator", level="ERROR"
        ):
            response = self.client.post("/api/v2/validate", json={"world_spec": {}, "npc_document": {}})

        self.assertEqual(response.status_code, 500)
        self.assertNotIn("internal detail", response.text)

    def test_storage_failures_have_a_fixed_message(self):
        with patch.object(app.state.v2_store, "list_projects", side_effect=OSError("disk /secret/path")), self.assertLogs(
            "npc_simulator", level="ERROR"
        ):
            response = self.client.get("/api/v2/projects")

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json(), {"detail": "Stored data could not be read or written."})

    def test_owner_quota_and_busy_files_are_distinguishable(self):
        pid = self.create_project()
        self.use(DocumentStore(policy=replace(FILE_POLICY, max_owner_bytes=1024), backend=MemoryBackend()))
        response = self.client.post("/api/v2/projects", json={"name": "x" * 200, "world_spec": {
            **unnamed_spec(), "states": ["Idle"] + [f"state_{i}" for i in range(49)]}})
        self.assertEqual(response.status_code, 413, response.text)
        self.assertEqual(response.json()["detail"]["reason"], "owner_quota")
        self.assertIn("저장 한도 초과(요청 본문이 아니라 계정 총량)", response.json()["detail"]["message"])
        with patch.object(app.state.v2_store, "delete_project", side_effect=StorageBusyError("in use")):
            busy = self.client.delete(f"/api/v2/projects/{pid}")
        self.assertEqual((busy.status_code, busy.headers["retry-after"]), (503, "2"))

    def test_the_import_limit_follows_the_owner_total_of_the_mode(self):
        headers = {"Content-Type": "application/json"}
        for backend, policy, note in (
            (MemoryBackend(), replace(MEMORY_POLICY, max_owner_bytes=3 * 1024 * 1024), "메모리 모드 한도 3MB"),
            (None, replace(FILE_POLICY, max_owner_bytes=4 * 1024 * 1024), None),
        ):
            with self.subTest(note=note), tempfile.TemporaryDirectory() as tmpdir:
                self.use(DocumentStore(Path(tmpdir), policy=policy, backend=backend))
                pid = self.create_project()
                url = f"/api/v2/projects/{pid}/imports"
                limit = policy.max_owner_bytes
                within = self.client.post(url, content=b" " * limit, headers=headers)
                over = self.client.post(url, content=b" " * (limit + 1), headers=headers)

                self.assertNotEqual(within.status_code, 413)
                self.assertEqual(over.status_code, 413)
                self.assertEqual("메모리 모드" in over.json()["detail"], note is not None)
                if note:
                    self.assertIn(note, over.json()["detail"])

    def test_restore_reports_each_npc_and_the_failed_ones(self):
        pid, imported = self.imported()
        bundle = self.client.get(f"/api/v2/projects/{pid}/bundle").json()
        stale = json.loads(json.dumps(bundle["npcs"][0]))
        stale["document"]["npc_id"] = "stale"
        stale["document"]["nodes"][1]["state_context"] = "Removed"
        bundle["npcs"].append(stale)

        response = self.client.post("/api/v2/projects/prj_restored/imports", json=bundle)

        self.assertEqual(response.status_code, 201, response.text)
        body = response.json()
        self.assertEqual(
            {item["npc_id"]: item["production_readiness"] for item in body["npcs"]},
            {imported["npc_id"]: "READY", "stale": "FAILED"},
        )
        self.assertEqual((body["failed_npcs"], body["needs_attention_count"]), (["stale"], 1))
        report = self.client.get("/api/v2/projects/prj_restored/npcs/stale").json()["validation"]
        self.assertEqual(report["production_readiness"], "FAILED")

    def test_cached_reads_need_no_cpu_and_misses_respect_the_cap(self):
        pid, imported = self.imported()
        url = f"/api/v2/projects/{pid}/npcs/{imported['npc_id']}"
        busy = V2Limits(max_cpu_tasks=1)
        self.assertTrue(busy.cpu.acquire(blocking=False))
        with patch.object(app.state, "v2_limits", busy), patch.object(
            validation_report, "validate_npc", side_effect=AssertionError("should come from the cache")
        ):
            self.assertEqual(self.client.get(url).status_code, 200)
            self.assertEqual(self.client.get(f"{url}/revisions/r1").status_code, 200)

        spec = self.client.get(f"/api/v2/projects/{pid}").json()
        changed = self.client.put(f"/api/v2/projects/{pid}/world-spec", json=spec["world_spec"],
                                  headers={"If-Match": spec["world_spec_revision"]})
        self.assertEqual(changed.status_code, 200, changed.text)
        with patch.object(app.state, "v2_limits", busy):
            missed = self.client.get(url)
        self.assertEqual((missed.status_code, missed.headers["retry-after"]), (503, "2"))

        with patch.object(validation_report, "validate_npc", side_effect=validation_report.validate_npc) as validate:
            for _ in range(5):
                self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(validate.call_count, 1)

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


class V2ConfigurationTests(V2ApiTestCase):
    """Memory expiry and the V2_* environment variables, through the API."""

    def test_idle_memory_data_expires_and_use_keeps_it(self):
        now = [1000.0]
        self.use(DocumentStore(backend=MemoryBackend(ttl_seconds=100, clock=lambda: now[0])))
        pid, imported = self.imported()
        for _ in range(3):
            now[0] += 99
            self.assertEqual(self.client.get(f"/api/v2/projects/{pid}").status_code, 200)

        now[0] += 100

        for path in (f"/api/v2/projects/{pid}", f"/api/v2/projects/{pid}/npcs/{imported['npc_id']}",
                     f"/api/v2/projects/{pid}/bundle"):
            self.assertEqual(self.client.get(path).status_code, 404, path)
        self.assertEqual(self.client.get("/api/v2/projects").json(), {"projects": []})

    def test_storage_mode_follows_persistence_with_that_modes_defaults(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(DocumentStore, "cleanup_orphans", return_value=0):
            self.assertEqual((create_store(True).mode, create_store(True).policy), ("file", FILE_POLICY))
            memory = create_store(False)
        self.assertEqual((memory.mode, memory.policy), ("memory", MEMORY_POLICY))
        self.assertEqual((memory.backend.ttl_seconds, memory.backend.max_total_bytes), (86_400, 256 * 1024 * 1024))

    def test_environment_variables_change_every_limit(self):
        env = {
            "V2_MAX_PROJECTS": "1", "V2_MAX_NPCS_PER_PROJECT": "2", "V2_MAX_REVISIONS": "3",
            "V2_MAX_OWNER_BYTES": "200000", "V2_MAX_DOCUMENT_BYTES": "100000",
            "V2_MEMORY_TTL_SECONDS": "600", "V2_MEMORY_TOTAL_BYTES": "300000",
            "V2_VALIDATE_PER_MINUTE": "4", "V2_IMPORTS_PER_HOUR": "5", "V2_WORLD_SPEC_PER_MINUTE": "6",
            "V2_MAX_CPU_TASKS": "7", "V2_EXPORTS_PER_HOUR": "8", "V2_REPORT_COMPUTES_PER_MINUTE": "9",
            "V2_MAX_CONCURRENT_UPLOADS": "3", "V2_UPLOAD_TIMEOUT_SECONDS": "45",
        }
        with patch.dict(os.environ, env, clear=True):
            store, limits = create_store(False), V2Limits.from_env()

        self.assertEqual(store.policy, StoragePolicy(1, 2, 3, 200_000, 100_000))
        self.assertEqual((store.backend.ttl_seconds, store.backend.max_total_bytes), (600, 300_000))
        names = ("validate", "imports", "world_spec", "exports", "reports")
        self.assertEqual([limits.rates[name].limit for name in names], [4, 5, 6, 8, 9])
        self.assertEqual(limits.max_cpu_tasks, 7)
        self.assertEqual((limits.max_uploads, limits.upload_timeout), (3, 45))
        self.use(store)
        self.create_project()
        second = self.client.post("/api/v2/projects", json={"name": "x", "world_spec": unnamed_spec()})
        self.assertEqual(second.status_code, 409)

    def test_invalid_environment_values_keep_safe_values(self):
        env = {"V2_MAX_PROJECTS": "many", "V2_MAX_REVISIONS": "0", "V2_MAX_CPU_TASKS": "-1",
               "V2_MEMORY_TTL_SECONDS": "5", "V2_VALIDATE_PER_MINUTE": ""}
        with patch.dict(os.environ, env, clear=True), self.assertLogs("npc_simulator", level="WARNING"):
            store, limits = create_store(False), V2Limits.from_env()

        self.assertEqual((store.policy.max_projects, store.policy.max_revisions), (5, 2))
        self.assertEqual((limits.max_cpu_tasks, limits.rates["validate"].limit), (1, 30))
        self.assertEqual(store.backend.ttl_seconds, 60)


class V2LimitTests(V2ApiTestCase):
    EMPTY = {"world_spec": {}, "npc_document": {}}

    def validate(self, client=None):
        return (client or self.client).post("/api/v2/validate", json=self.EMPTY)

    def assert_limited(self, response, status, retry_after):
        self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(response.headers["retry-after"], str(retry_after))

    def test_default_limits_match_the_design(self):
        limits = V2Limits()

        self.assertEqual(
            {name: (item.limit, item.window_seconds) for name, item in limits.rates.items()},
            {"validate": (30, 60), "imports": (10, 3600), "world_spec": (10, 60), "exports": (30, 3600),
             "reports": (120, 60)},
        )
        self.assertEqual(limits.max_cpu_tasks, 2)

    def test_validate_limit_is_per_session_and_the_window_slides(self):
        now = [1000.0]
        self.use_limits(V2Limits(rates={"validate": 2}, clock=lambda: now[0]))
        self.assertEqual([self.validate().status_code for _ in range(2)], [200, 200])
        now[0] += 15

        self.assert_limited(self.validate(), 429, 45)
        self.assertEqual(self.validate(self.other).status_code, 200)
        now[0] += 45
        self.assertEqual(self.validate().status_code, 200)

    def test_import_and_world_spec_limits_and_free_get_routes(self):
        self.use_limits(V2Limits(rates={"imports": 1, "world_spec": 1}, clock=lambda: 50.0))
        pid, _ = self.imported()
        self.assert_limited(self.client.post(f"/api/v2/projects/{pid}/imports", json=v1_bundle()), 429, 3600)
        project = self.client.get(f"/api/v2/projects/{pid}").json()
        url = f"/api/v2/projects/{pid}/world-spec"
        headers = {"If-Match": project["world_spec_revision"]}
        self.assertEqual(self.client.put(url, json=project["world_spec"], headers=headers).status_code, 200)
        self.assert_limited(self.client.put(url, json=project["world_spec"], headers=headers), 429, 60)
        for _ in range(50):
            self.assertEqual(self.client.get(f"/api/v2/projects/{pid}").status_code, 200)

    def test_a_full_memory_store_answers_503_with_retry_after(self):
        self.use(DocumentStore(backend=MemoryBackend(max_total_bytes=10)))

        response = self.client.post("/api/v2/projects", json={"name": "x", "world_spec": unnamed_spec()})

        self.assert_limited(response, 503, 60)

    def test_a_cpu_slot_is_released_after_every_kind_of_outcome(self):
        limits = self.use_limits(V2Limits(max_cpu_tasks=1))
        for body in (b"{", b"[1]", b"{}"):
            self.client.post("/api/v2/validate", content=body, headers={"Content-Type": "application/json"})
        with patch("api_v2.validate_npc", side_effect=RuntimeError("boom")), self.assertLogs("npc_simulator"):
            self.assertEqual(self.validate().status_code, 500)

        self.assertEqual(self.validate().status_code, 200)
        self.assertTrue(limits.cpu.acquire(blocking=False))
        limits.cpu.release()


class V2CpuCapTests(unittest.IsolatedAsyncioTestCase):
    BODY = {"world_spec": {}, "npc_document": {}}

    def use_limits(self, limits):
        limits_patch = patch.object(app.state, "v2_limits", limits)
        limits_patch.start()
        self.addCleanup(limits_patch.stop)

    def client(self):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")

    async def test_two_tasks_run_and_the_third_gets_503_without_using_its_quota(self):
        self.use_limits(V2Limits(rates={"validate": 1}))
        release = threading.Event()
        running = threading.Semaphore(0)

        def slow_validate(*args, **kwargs):
            running.release()
            if not release.wait(timeout=10):
                raise TimeoutError("not released")
            return {"production_readiness": "FAILED"}

        with patch("api_v2.validate_npc", side_effect=slow_validate):
            async with self.client() as first, self.client() as second, self.client() as third:
                tasks = [asyncio.create_task(client.post("/api/v2/validate", json=self.BODY))
                         for client in (first, second)]
                try:
                    for _ in range(2):
                        self.assertTrue(await asyncio.to_thread(running.acquire, True, 5))
                    busy = await third.post("/api/v2/validate", json=self.BODY)
                finally:
                    release.set()
                finished = await asyncio.gather(*tasks)
                # The refused session still has its one call.
                retried = await third.post("/api/v2/validate", json=self.BODY)

        self.assertEqual(busy.status_code, 503)
        self.assertEqual(busy.headers["retry-after"], "2")
        self.assertEqual([response.status_code for response in finished], [200, 200])
        self.assertEqual(retried.status_code, 200)

    async def test_an_unfinished_upload_does_not_hold_a_cpu_slot(self):
        self.use_limits(V2Limits(max_cpu_tasks=1))
        started, finish = asyncio.Event(), asyncio.Event()

        async def slow_body():
            yield b'{"world_spec": {}, '
            started.set()
            await finish.wait()
            yield b'"npc_document": {}}'

        async with self.client() as slow, self.client() as quick:
            upload = asyncio.create_task(
                slow.post("/api/v2/validate", content=slow_body(), headers={"Content-Type": "application/json"})
            )
            try:
                await asyncio.wait_for(started.wait(), 5)
                during = await quick.post("/api/v2/validate", json=self.BODY)
            finally:
                finish.set()
            completed = await upload

        self.assertEqual(during.status_code, 200, during.text)
        self.assertEqual(completed.status_code, 200, completed.text)


class V2ImportUploadCapTests(unittest.IsolatedAsyncioTestCase):
    """An import body may be as large as everything its owner can store, and it is held in
    memory, so only a few may be in progress at once."""

    # No such project: an upload that is let through ends in 404.
    URL = "/api/v2/projects/prj_none/imports"

    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        store_patch = patch.object(app.state, "v2_store", DocumentStore(Path(tmpdir.name)))
        store_patch.start()
        self.addCleanup(store_patch.stop)
        # Bodies the server asked to see more of, and so is holding in memory.
        self.receiving = []
        self.finish = asyncio.Event()

    def use_limits(self, limits):
        limits_patch = patch.object(app.state, "v2_limits", limits)
        limits_patch.start()
        self.addCleanup(limits_patch.stop)

    async def clients(self, count):
        clients = [
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")
            for _ in range(count)
        ]
        for client in clients:
            self.addAsyncCleanup(client.aclose)
            await client.get("/api/v2/projects")  # gets its session cookie
        return clients

    def slow_upload(self, client):
        async def body():
            yield b'{"blueprint": '
            self.receiving.append(client)
            await self.finish.wait()
            yield b"{}}"

        return asyncio.create_task(
            client.post(self.URL, content=body(), headers={"Content-Type": "application/json"})
        )

    async def settle(self, tasks):
        """Until each upload is either being received or already answered."""
        async with asyncio.timeout(10):
            while len(self.receiving) + sum(task.done() for task in tasks) < len(tasks):
                await asyncio.sleep(0.01)

    async def test_only_a_few_import_bodies_are_received_at_once(self):
        # Enough CPU slots that only the upload cap refuses anything here.
        self.use_limits(V2Limits(max_cpu_tasks=8))
        tasks = [self.slow_upload(client) for client in await self.clients(8)]
        try:
            await self.settle(tasks)
            held = len(self.receiving)
            refused = [task.result() for task in tasks if task.done()]
        finally:
            self.finish.set()
        responses = await asyncio.gather(*tasks)

        self.assertEqual(held, 4)
        self.assertEqual(
            [(response.status_code, response.headers.get("retry-after")) for response in refused], [(503, "2")] * 4
        )
        self.assertEqual(sorted(response.status_code for response in responses), [404] * 4 + [503] * 4)

    async def test_one_session_has_one_import_in_progress(self):
        self.use_limits(V2Limits())
        mine, theirs = await self.clients(2)
        tasks = [self.slow_upload(mine)]
        try:
            await self.settle(tasks)
            tasks.append(self.slow_upload(mine))
            await self.settle(tasks)
            tasks.append(self.slow_upload(theirs))
            await self.settle(tasks)
            held = list(self.receiving)
        finally:
            self.finish.set()
        responses = await asyncio.gather(*tasks)

        self.assertEqual(held, [mine, theirs])
        self.assertEqual([response.status_code for response in responses], [404, 503, 404])

    async def test_a_stalled_upload_times_out_and_gives_up_its_place(self):
        self.use_limits(V2Limits(max_uploads=1, upload_timeout=0.3))
        stalled, next_one = await self.clients(2)

        timed_out = await asyncio.wait_for(self.slow_upload(stalled), 10)
        self.finish.set()
        accepted = await next_one.post(self.URL, json={"blueprint": {}})

        self.assertEqual(timed_out.status_code, 408, timed_out.text)
        self.assertEqual(accepted.status_code, 404, accepted.text)

    async def test_every_outcome_gives_up_the_place(self):
        limits = V2Limits(max_uploads=1, max_cpu_tasks=1)
        self.use_limits(limits)
        (client,) = await self.clients(1)
        headers = {"Content-Type": "application/json"}

        first = [await client.post(self.URL, content=body, headers=headers) for body in (b"{", b"[1]", b"{}")]
        self.assertTrue(limits.cpu.acquire(blocking=False))
        busy = await client.post(self.URL, json={})
        limits.cpu.release()
        too_large = await client.post(self.URL, content=b" " * (51 * 1024 * 1024), headers=headers)
        last = await client.post(self.URL, json={"blueprint": {}})

        self.assertTrue(all(response.status_code < 500 for response in first))
        self.assertEqual((busy.status_code, too_large.status_code, last.status_code), (503, 413, 404))


class V2ReportReadLimitTests(V2ApiTestCase):
    """Reading a report that is not cached validates, so it needs limits of its own."""

    def npc_urls(self, client, *npc_ids) -> list[str]:
        response = client.post("/api/v2/projects", json={"name": "town", "world_spec": unnamed_spec()})
        pid = response.json()["project_id"]
        for npc_id in npc_ids:
            imported = client.post(f"/api/v2/projects/{pid}/imports?npc_id={npc_id}", json=v1_bundle())
            self.assertEqual(imported.status_code, 201, imported.text)
        return [f"/api/v2/projects/{pid}/npcs/{npc_id}" for npc_id in npc_ids]

    def forget_cached_reports(self):
        version = patch.object(validation_report, "VALIDATOR_VERSION", validation_report.VALIDATOR_VERSION + 1)
        version.start()
        self.addCleanup(version.stop)

    def counting_validator(self):
        counter = patch.object(validation_report, "validate_npc", side_effect=validation_report.validate_npc)
        mock = counter.start()
        self.addCleanup(counter.stop)
        return mock

    def stop_caching(self):
        """Fill the owner's quota, so that a computed report cannot be stored."""
        store = app.state.v2_store
        owners = [name for name in store.backend.children(())]
        used = max(store.backend.usage((owner,)) for owner in owners)
        store.policy = replace(store.policy, max_owner_bytes=used)

    def test_one_session_cannot_hold_every_cpu_slot(self):
        mine = self.npc_urls(self.client, "mine_1", "mine_2")
        theirs = self.npc_urls(self.other, "theirs_1")
        self.forget_cached_reports()
        real = validation_report.validate_npc
        computing, release = threading.Semaphore(0), threading.Event()

        def slow_for_me(document, spec, *args, **kwargs):
            if document.npc_id.startswith("mine"):
                computing.release()
                release.wait(timeout=10)
            return real(document, spec, *args, **kwargs)

        results = {}

        def read(name, client, url):
            results[name] = client.get(url)

        threads = [threading.Thread(target=read, args=(f"mine{i}", self.client, url)) for i, url in enumerate(mine)]
        with patch.object(validation_report, "validate_npc", side_effect=slow_for_me):
            try:
                threads[0].start()
                self.assertTrue(computing.acquire(timeout=5))
                threads[1].start()
                # Either the second read is refused at once, or it starts computing too.
                for _ in range(100):
                    if "mine1" in results or computing.acquire(timeout=0.05):
                        break
                neighbour = self.other.get(theirs[0])
            finally:
                release.set()
                for thread in threads:
                    thread.join(timeout=10)

        self.assertEqual(neighbour.status_code, 200, neighbour.text)
        self.assertEqual(results["mine0"].status_code, 200)
        self.assertEqual((results["mine1"].status_code, results["mine1"].headers.get("retry-after")), (503, "2"))
        self.assertEqual(self.client.get(mine[1]).status_code, 200)

    def test_computing_reports_is_rate_limited_per_session_even_when_nothing_can_be_cached(self):
        self.use_limits(V2Limits(rates={"reports": 3}, clock=lambda: 20.0))
        mine = self.npc_urls(self.client, "mine_1")[0]
        theirs = self.npc_urls(self.other, "theirs_1")[0]
        self.forget_cached_reports()
        self.stop_caching()
        validate = self.counting_validator()

        statuses = [self.client.get(mine).status_code for _ in range(3)]
        # Near the quota nothing is stored, so each of those reads validated again.
        self.assertEqual((statuses, validate.call_count), ([200] * 3, 3))
        limited = self.client.get(f"{mine}/revisions/r1")

        self.assertEqual((limited.status_code, limited.headers.get("retry-after")), (429, "60"))
        self.assertEqual(validate.call_count, 3)
        self.assertEqual(self.other.get(theirs).status_code, 200)

    def test_cached_reads_are_not_rate_limited_and_a_busy_answer_costs_nothing(self):
        limits = self.use_limits(V2Limits(rates={"reports": 1}, max_cpu_tasks=1))
        first, second = self.npc_urls(self.client, "mine_1", "mine_2")
        for _ in range(10):
            self.assertEqual(self.client.get(first).status_code, 200)
        self.forget_cached_reports()

        self.assertTrue(limits.cpu.acquire(blocking=False))
        try:
            self.assertEqual(self.client.get(first).status_code, 503)
        finally:
            limits.cpu.release()

        self.assertEqual(self.client.get(first).status_code, 200)
        for _ in range(10):
            self.assertEqual(self.client.get(first).status_code, 200)
        self.assertEqual(self.client.get(second).status_code, 429)

    def test_the_default_report_limit_covers_opening_every_npc_of_a_project(self):
        # The export preview reads each NPC without a cached report, one after another.
        self.assertGreaterEqual(V2Limits().rates["reports"].limit, FILE_POLICY.max_npcs_per_project)


SECRET_KEY = "SECRET-client-key-9876"
CLIENT_KEY = "client-key-123456"
JOB_KEYS = {
    "job_id", "status", "stage", "project_id", "result_ref", "validation_summary", "metrics",
    "error", "error_code", "message", "created_at", "updated_at",
}
STUB_METRICS = {
    "model_calls": 1, "retries": 0, "input_tokens": 10, "output_tokens": 5, "thought_tokens": 0,
    "latency_ms": 3, "auto_set_state": 0, "budget_overrun": {}, "schema_demoted": [], "max_output_tokens": None,
}


def stub_generation(npc_id=None) -> Generation:
    data = npc_data()
    if npc_id:
        data["npc_id"] = npc_id
        data["profile"]["system_name"] = npc_id
    return Generation(
        document=NpcDocument.model_validate(data),
        notes=[],
        metrics=dict(STUB_METRICS),
        validation=validate_npc(data, world_spec_data()),
    )


class V2GenerationApiTestCase(V2ApiTestCase):
    """Generation jobs with a stubbed model, on an orchestrator that v1 and v2 share."""

    def setUp(self):
        super().setUp()
        self.calls = []
        self.releases = []
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        env = patch.dict(os.environ, {"GEMINI_API_KEY": "test-key", "GOOGLE_API_KEY": ""}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        self.orch = Orchestrator(output_dir=Path(tmpdir.name))
        self.orch.persist_job_state = False
        self.orch.max_active_generations = 2
        self.orch.max_generations_per_hour = 50
        self.jobs = create_v2_jobs(self.orch, lambda: app.state.v2_store)
        for target in (patch("main.orchestrator", self.orch), patch.object(app.state, "v2_jobs", self.jobs)):
            target.start()
            self.addCleanup(target.stop)

    def tearDown(self):
        # Runs before every cleanup, so the patches and directories the jobs use are still
        # there while they finish: release what is blocked, then wait for v2 and v1 jobs.
        for release in self.releases:
            release.set()
        self.jobs.shutdown(wait=True)
        self.orch._job_executor.shutdown(wait=True)
        super().tearDown()

    def model(self, wait=None, error=None, started=None):
        if wait is not None:
            self.releases.append(wait)

        def fake(world_spec, concept, **kwargs):
            self.calls.append((concept, kwargs))
            if started is not None:
                started.set()
            if wait is not None and not wait.wait(5):
                raise TimeoutError("the test did not release the model")
            if error is not None:
                raise error
            return stub_generation(kwargs.get("npc_id"))

        patcher = patch("pipeline_v2.generate_npc", side_effect=fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, project_id, client=None, **body):
        return (client or self.client).post(f"/api/v2/projects/{project_id}/npcs", json={"concept": "a guard", **body})

    def wait_job(self, job_id, client=None):
        for _ in range(500):
            job = (client or self.client).get(f"/api/v2/jobs/{job_id}").json()
            if job["status"] in ("COMPLETED", "FAILED"):
                self.wait_slots_free()
                return job
            time.sleep(0.01)
        self.fail("the job did not finish")

    def wait_slots_free(self):
        for _ in range(500):
            if self.orch._active_generations == 0:
                return
            time.sleep(0.01)
        self.fail("the generation slot was not released")

    def run_job(self, project_id, **body):
        response = self.post(project_id, **body)
        self.assertEqual(response.status_code, 202, response.text)
        return self.wait_job(response.json()["job_id"])

    def assert_nothing_started(self):
        self.assertEqual(self.orch._active_generations, 0)
        self.assertEqual(self.orch._generation_attempts, {})
        self.assertEqual(app.state.v2_jobs._jobs, {})
        self.assertEqual(self.calls, [])


class V2GenerationJobTests(V2GenerationApiTestCase):
    def test_a_generation_job_completes_and_stores_the_npc_in_both_store_modes(self):
        with tempfile.TemporaryDirectory() as directory:
            for mode, store in (
                ("memory", DocumentStore(backend=MemoryBackend())),
                ("file", DocumentStore(Path(directory))),
            ):
                with self.subTest(mode=mode):
                    self.use(store)
                    self.orch.persist_job_state = mode == "file"
                    self.model()
                    pid = self.create_project()

                    response = self.post(pid, client_api_key=CLIENT_KEY)

                    self.assertEqual(response.status_code, 202, response.text)
                    job = response.json()
                    self.assertEqual(set(job), JOB_KEYS)
                    self.assertEqual(response.headers["location"], f"/api/v2/jobs/{job['job_id']}")
                    self.assertNotIn(CLIENT_KEY, response.text)
                    done = self.wait_job(job["job_id"])
                    self.assertEqual(set(done), JOB_KEYS)
                    self.assertEqual((done["status"], done["stage"]), ("COMPLETED", "completed"))
                    self.assertEqual(done["result_ref"], {"project_id": pid, "npc_id": "guard_kim", "revision_id": "r1"})
                    self.assertEqual(
                        set(done["validation_summary"]),
                        {"production_readiness", "overall_score", "issue_count", "issues_by_severity"},
                    )
                    self.assertIsInstance(done["validation_summary"]["issues_by_severity"], dict)
                    self.assertEqual(done["metrics"], STUB_METRICS)
                    self.assertIsNone(done["error"])
                    self.assertIsNone(done["error_code"])

                    npc = self.client.get(f"/api/v2/projects/{pid}/npcs/guard_kim")
                    self.assertEqual(npc.status_code, 200, npc.text)
                    self.assertIn("production_readiness", npc.json()["validation"])
                    revisions = self.client.get(f"/api/v2/projects/{pid}/npcs/guard_kim/revisions").json()["revisions"]
                    self.assertEqual([(item["revision_id"], item["reason"]) for item in revisions], [("r1", "generated")])
                    self.assertEqual([item["project_id"] for item in self.client.get("/api/v2/projects").json()["projects"]], [pid])

                    if mode == "file":
                        job_files = list((Path(directory) / ".jobs").glob("*.json"))
                        self.assertEqual([path.stem for path in job_files], [job["job_id"]])
                        text = job_files[0].read_text(encoding="utf-8")
                        for secret in (CLIENT_KEY, "test-key", "client_api_key"):
                            self.assertNotIn(secret, text)
                        self.assertEqual(json.loads(text)["status"], "COMPLETED")
            # Memory mode wrote nothing: the only job file belongs to the file-mode run.
            self.assertEqual(len(list((Path(directory) / ".jobs").glob("*.json"))), 1)

    def test_a_model_id_that_is_taken_gets_a_free_one(self):
        self.model()
        pid = self.create_project()
        first = self.run_job(pid)
        second = self.run_job(pid)

        self.assertEqual(first["result_ref"]["npc_id"], "guard_kim")
        self.assertEqual(second["result_ref"]["npc_id"], "guard_kim_2")

    def test_the_request_is_passed_to_the_model_with_a_stripped_concept(self):
        self.model()
        pid = self.create_project()

        job = self.run_job(pid, concept="  \n a guard \t ", npc_id="chosen_one", max_dialogue_depth=5, client_api_key=CLIENT_KEY)

        self.assertEqual(job["result_ref"]["npc_id"], "chosen_one")
        (concept, kwargs), = self.calls
        self.assertEqual(concept, "a guard")
        self.assertEqual(kwargs["npc_id"], "chosen_one")
        self.assertEqual(kwargs["max_dialogue_depth"], 5)
        self.assertEqual(kwargs["api_key"], CLIENT_KEY)

    def test_failed_jobs_map_to_public_error_codes(self):
        quota = genai_errors.APIError(429, {"error": {"message": "quota", "status": "RESOURCE_EXHAUSTED"}})
        rejected = genai_errors.APIError(403, {"error": {"message": "denied", "status": "PERMISSION_DENIED"}})
        cases = (
            (GenerationFailed("x", 3), "generation_failed", GENERATION_FAILED_MESSAGE),
            (quota, "quota_exceeded", public_error_message(quota)),
            (rejected, "api_rejected", public_error_message(rejected)),
            (RuntimeError("anything"), "internal_error", GENERATION_FAILED_MESSAGE),
        )
        pid = self.create_project()
        for error, code, message in cases:
            with self.subTest(code=code), patch("pipeline_v2.generate_npc", side_effect=error):
                job = self.run_job(pid)
                self.assertEqual((job["status"], job["stage"], job["error_code"]), ("FAILED", "failed", code))
                self.assertEqual(job["message"], message)
                self.assertEqual(job["error"], message)
                self.assertIsNone(job["result_ref"])
        self.assertEqual(self.client.get(f"/api/v2/projects/{pid}/npcs").json()["npcs"], [])

    def test_a_duplicate_explicit_id_race_is_a_conflict(self):
        self.model()
        pid = self.create_project()
        with patch.object(DocumentStore, "create_npc", side_effect=AlreadyExistsError("NPC 'raced' already exists")):
            job = self.run_job(pid, npc_id="raced")

        self.assertEqual((job["status"], job["error_code"]), ("FAILED", "conflict"))
        self.assertEqual(job["message"], ALREADY_EXISTS_MESSAGE)


class V2GenerationLimitTests(V2GenerationApiTestCase):
    def v1_blocking(self):
        started, release = threading.Event(), threading.Event()

        def blocked(*args, **kwargs):
            started.set()
            if not release.wait(timeout=5):
                raise TimeoutError("test generation was not released")
            return {"generation_id": "blocked", "status": "SUCCESS"}

        patcher = patch.object(self.orch, "execute_pipeline", side_effect=blocked)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.releases.append(release)
        return started, release

    def test_a_running_v2_job_blocks_v1_and_v2_requests(self):
        self.orch.max_active_generations = 1
        started, release = threading.Event(), threading.Event()
        self.model(wait=release, started=started)
        pid = self.create_project()
        first = self.post(pid)
        self.assertEqual(first.status_code, 202, first.text)
        self.assertTrue(started.wait(5))

        v1 = self.client.post("/api/v1/generation-jobs", json={"user_prompt": "x"})
        v1_sync = self.client.post("/api/v1/generate", json={"user_prompt": "x"})
        v2 = self.post(pid)

        for response in (v1, v1_sync, v2):
            self.assertEqual(response.status_code, 429, response.text)
            self.assertEqual(response.headers["retry-after"], "2")
        self.assertEqual(self.orch._active_generations, 1)
        release.set()
        self.assertEqual(self.wait_job(first.json()["job_id"])["status"], "COMPLETED")
        self.assertEqual(self.post(pid).status_code, 202)

    def test_a_running_v1_job_blocks_v2_requests(self):
        self.orch.max_active_generations = 1
        started, release = self.v1_blocking()
        self.model()
        pid = self.create_project()
        v1 = self.client.post("/api/v1/generation-jobs", json={"user_prompt": "x"})
        self.assertEqual(v1.status_code, 202, v1.text)
        self.assertTrue(started.wait(5))

        blocked = self.post(pid)

        self.assertEqual(blocked.status_code, 429, blocked.text)
        self.assertEqual(blocked.headers["retry-after"], "2")
        self.assertEqual(self.calls, [])
        release.set()
        self.wait_slots_free()
        self.assertEqual(self.run_job(pid)["status"], "COMPLETED")

    def test_slots_return_to_zero_after_completed_and_failed_jobs(self):
        self.orch.max_active_generations = 1
        pid = self.create_project()
        with patch("pipeline_v2.generate_npc", side_effect=GenerationFailed("x", 3)):
            self.assertEqual(self.run_job(pid)["status"], "FAILED")
        self.assertEqual(self.orch._active_generations, 0)
        self.model()
        self.assertEqual(self.run_job(pid)["status"], "COMPLETED")
        self.assertEqual(self.orch._active_generations, 0)

    def test_the_hourly_limit_is_shared_with_v1_and_scoped_to_the_session(self):
        self.orch.max_generations_per_hour = 1
        self.model()
        pid = self.create_project()
        other_pid = self.other.post(
            "/api/v2/projects", json={"name": "theirs", "world_spec": unnamed_spec()}
        ).json()["project_id"]
        with patch.object(self.orch, "execute_pipeline", return_value={"generation_id": "g", "status": "SUCCESS"}):
            self.assertEqual(self.client.post("/api/v1/generate", json={"user_prompt": "x"}).status_code, 200)
            limited = self.post(pid)
            separate = self.post(other_pid, client=self.other)

        self.assertEqual(limited.status_code, 429, limited.text)
        self.assertGreaterEqual(int(limited.headers["retry-after"]), 1)
        self.assertEqual(separate.status_code, 202, separate.text)
        self.assertEqual(self.wait_job(separate.json()["job_id"], self.other)["status"], "COMPLETED")
        self.assertEqual(len(self.calls), 1)

    def test_a_v2_job_counts_against_the_hourly_limit_of_v1(self):
        self.orch.max_generations_per_hour = 1
        self.model()
        pid = self.create_project()
        self.assertEqual(self.run_job(pid)["status"], "COMPLETED")

        v2 = self.post(pid)
        v1 = self.client.post("/api/v1/generation-jobs", json={"user_prompt": "x"})
        v1_sync = self.client.post("/api/v1/generate", json={"user_prompt": "x"})

        for response in (v2, v1, v1_sync):
            self.assertEqual(response.status_code, 429, response.text)
            self.assertGreaterEqual(int(response.headers["retry-after"]), 1)
        self.assertEqual(len(self.calls), 1)


class V2GenerationRefusalTests(V2GenerationApiTestCase):
    def test_another_session_cannot_see_a_job_or_start_one_in_a_foreign_project(self):
        self.orch.max_generations_per_hour = 1
        self.model()
        pid = self.create_project()

        foreign = self.post(pid, client=self.other)

        self.assertEqual(foreign.status_code, 404, foreign.text)
        self.assert_nothing_started()
        job = self.run_job(pid)  # the 404 used none of the owner's hourly budget
        self.assertEqual(job["status"], "COMPLETED")
        self.assertEqual(self.other.get(f"/api/v2/jobs/{job['job_id']}").status_code, 404)
        self.assertEqual(self.client.get(f"/api/v2/jobs/{job['job_id']}").status_code, 200)
        self.assertEqual(self.client.get("/api/v2/jobs/" + "0" * 32).status_code, 404)
        self.assertEqual(self.client.get("/api/v2/jobs/unknown").status_code, 404)

    def test_the_model_key_is_required_but_a_client_key_alone_is_enough(self):
        self.model()
        pid = self.create_project()
        with patch.dict(os.environ, {"GEMINI_API_KEY": "", "GOOGLE_API_KEY": ""}):
            missing = self.post(pid)
            self.assert_nothing_started()
            accepted = self.post(pid, client_api_key=CLIENT_KEY)

        self.assertEqual(missing.status_code, 503, missing.text)
        self.assertEqual(accepted.status_code, 202, accepted.text)
        self.assertEqual(self.wait_job(accepted.json()["job_id"])["status"], "COMPLETED")
        self.assertEqual(self.calls[0][1]["api_key"], CLIENT_KEY)

    def test_an_unknown_project_is_404(self):
        self.model()
        self.assertEqual(self.post("prj_unknown").status_code, 404)
        self.assert_nothing_started()

    def test_a_full_project_is_409(self):
        with tempfile.TemporaryDirectory() as directory:
            self.use(DocumentStore(Path(directory), policy=replace(FILE_POLICY, max_npcs_per_project=1)))
            self.model()
            pid, _ = self.imported()

            response = self.post(pid)

            self.assertEqual(response.status_code, 409, response.text)
            self.assert_nothing_started()

    def test_a_bad_explicit_npc_id_is_422_and_a_taken_one_409(self):
        self.model()
        pid, imported = self.imported()
        taken = imported["npc_id"]
        for bad in ("bad-id", "con", "COM1", " guard", "guard\n", "", "x" * 65):
            with self.subTest(npc_id=bad):
                response = self.post(pid, npc_id=bad)
                self.assertEqual(response.status_code, 422, response.text)
                self.assert_nothing_started()
        with self.subTest(npc_id=taken):
            response = self.post(pid, npc_id=taken)
            self.assertEqual(response.status_code, 409, response.text)
            self.assert_nothing_started()

    def test_an_id_that_differs_only_in_case_is_422_and_names_the_existing_one(self):
        self.model()
        pid, imported = self.imported()
        existing = imported["npc_id"]
        twin = existing.swapcase()
        self.assertNotEqual(twin, existing)

        response = self.post(pid, npc_id=twin)

        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn(f"differs from '{existing}' only in letter case", response.text)
        self.assert_nothing_started()

    def test_invalid_bodies_are_422_and_start_nothing(self):
        self.model()
        pid = self.create_project()
        bodies = {
            "empty concept": {"concept": ""},
            "blank concept": {"concept": "   "},
            "long concept": {"concept": "x" * 4001},
            "no concept": {},
            "depth 0": {"concept": "a", "max_dialogue_depth": 0},
            "depth 9": {"concept": "a", "max_dialogue_depth": 9},
            "short key": {"concept": "a", "client_api_key": "1234567"},
            "blank key": {"concept": "a", "client_api_key": " " * 8},
            "padded short key": {"concept": "a", "client_api_key": "  1234567  "},
            "long key": {"concept": "a", "client_api_key": "k" * 257},
            "extra field": {"concept": "a", "unknown": 1},
            "list body": ["concept"],
            "string body": "concept",
        }
        for name, body in bodies.items():
            with self.subTest(name):
                response = self.client.post(f"/api/v2/projects/{pid}/npcs", json=body)
                self.assertEqual(response.status_code, 422, response.text)
                self.assert_nothing_started()

    def test_a_rejected_short_key_is_not_echoed(self):
        self.model()
        pid = self.create_project()

        response = self.post(pid, client_api_key="short12")

        self.assertEqual(response.status_code, 422, response.text)
        self.assertNotIn("short12", response.text)
        self.assert_nothing_started()

    def test_a_padded_client_key_is_trimmed_before_it_is_used(self):
        self.model()
        pid = self.create_project()

        job = self.run_job(pid, client_api_key=f"  {CLIENT_KEY}\n")

        self.assertEqual(job["status"], "COMPLETED")
        self.assertEqual(self.calls[0][1]["api_key"], CLIENT_KEY)

    def test_concept_limits_and_stripping(self):
        self.model()
        pid = self.create_project()

        job = self.run_job(pid, concept=" " + "x" * 4000 + " \n")

        self.assertEqual(job["status"], "COMPLETED")
        self.assertEqual(self.calls[0][0], "x" * 4000)

    def test_a_body_over_the_limit_is_413_declared_or_chunked(self):
        self.model()
        pid = self.create_project()
        headers = {"content-type": "application/json"}
        for body in (b" " * 70_000, iter([b" " * 40_000, b" " * 40_000])):
            response = self.client.post(f"/api/v2/projects/{pid}/npcs", content=body, headers=headers)
            self.assertEqual(response.status_code, 413, response.text)
            self.assert_nothing_started()


class V2GenerationSecretTests(V2GenerationApiTestCase):
    def test_a_client_key_never_reaches_a_response_a_log_or_a_job_file(self):
        with tempfile.TemporaryDirectory() as directory:
            self.use(DocumentStore(Path(directory)))
            self.orch.persist_job_state = True
            self.model(error=RuntimeError(f"boom {SECRET_KEY}"))
            pid = self.create_project()

            with self.assertLogs("npc_simulator", "ERROR") as logs:
                response = self.post(pid, client_api_key=SECRET_KEY)
                self.assertEqual(response.status_code, 202, response.text)
                job_id = response.json()["job_id"]
                done = self.wait_job(job_id)
                polled = self.client.get(f"/api/v2/jobs/{job_id}")

            self.assertEqual(done["status"], "FAILED")
            self.assertEqual(done["error_code"], "internal_error")
            self.assertEqual(self.calls[0][1]["api_key"], SECRET_KEY)
            self.assertNotIn(SECRET_KEY, "\n".join(logs.output))
            self.assertIn("boom", "\n".join(logs.output))
            self.assertNotIn(SECRET_KEY, response.text)
            self.assertNotIn(SECRET_KEY, polled.text)
            job_file = Path(directory) / ".jobs" / f"{job_id}.json"
            self.assertTrue(job_file.exists())
            self.assertNotIn(SECRET_KEY, job_file.read_text(encoding="utf-8"))
            self.assertNotIn("client_api_key", job_file.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
