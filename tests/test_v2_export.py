import csv
import gzip
import hashlib
import io
import json
import os
import re
import tarfile
import tempfile
import unittest
import zipfile
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from api_limits import V2Limits
from export import unity_zip
from export.runtime_package import RuntimePackageError, build_runtime_tarball
from export.unity_zip import ExportNameError, build_unity_export
from main import app
from npcdoc.losses import ImportLoss
from npcdoc.models import NpcDocument, WorldSpec
from storage.documents import DocumentStore
from tests.v2_fixtures import npc_data, world_spec_data


OWNER = "owner"
PROJECT = "prj_incinerator"
WHEN = datetime(2026, 11, 29, 12, 34, 56, tzinfo=UTC)
ROOT = f"Assets/NpcSim/{PROJECT}/"


def spec(**changes) -> WorldSpec:
    return WorldSpec.model_validate({**world_spec_data(), **changes})


def npc(npc_id: str = "guard_kim", change=None) -> NpcDocument:
    data = npc_data()
    data["npc_id"] = npc_id
    if change:
        change(data)
    return NpcDocument.model_validate(data)


def needs_review(data):
    data["nodes"][1]["is_end"] = False


def failed(data):
    data["nodes"][0]["options"][0]["next_node_id"] = "gone"


def unzip(content: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def make_package(directory: Path, **manifest) -> Path:
    """A stand-in for unity/com.npcsim.runtime, which lives on another branch."""
    package = directory / "runtime"
    (package / "Runtime").mkdir(parents=True)
    (package / "Samples~" / "Basic").mkdir(parents=True)
    (package / "package.json").write_text(
        json.dumps({"name": "com.npcsim.runtime", "version": "0.1.0", **manifest}), encoding="utf-8"
    )
    (package / "Runtime" / "NpcController.cs").write_bytes(b"// code\n")
    (package / "Runtime" / "NpcController.cs.meta").write_bytes(b"guid: 1\n")
    (package / "Samples~" / "Basic" / "guard.npc.json").write_bytes(b"{}\n")
    (package / ".DS_Store").write_bytes(b"junk")
    (package / "node_modules").mkdir()
    (package / "node_modules" / "x.js").write_bytes(b"junk")
    (package / "old-0.0.1.tgz").write_bytes(b"junk")
    return package


class StoreCase(unittest.TestCase):
    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.tmp = Path(tmpdir.name)
        self.store = DocumentStore(self.tmp / "store")
        self.store.create_project(OWNER, spec(), "소각장 도시")

    def add(self, document: NpcDocument, **options):
        return self.store.create_npc(OWNER, PROJECT, document, **options)

    def build(self, **options):
        project, revisions = self.store.export_project(OWNER, PROJECT)
        return build_unity_export(project, revisions, generated_at=options.pop("generated_at", WHEN), **options)


class LayoutTests(StoreCase):
    def test_zip_name_and_entries_follow_the_design(self):
        self.add(npc())
        self.add(npc("merchant", needs_review))

        export = self.build()
        files = unzip(export.content)

        self.assertEqual(export.file_name, "npcsim-prj_incinerator-20261129-123456.zip")
        self.assertEqual(
            sorted(files),
            [
                ROOT + name
                for name in (
                    "Localization/strings.ko.csv", "Npcs/guard_kim.npc.json", "Npcs/merchant.npc.json",
                    "README.md", "Reports/validation-report.json", "WorldSpec.npcworld.json",
                    "npcsim-manifest.json",
                )
            ],
        )
        self.assertFalse(any(name.endswith((".meta", ".cs", ".unity")) for name in files))
        self.assertTrue(all("/" in name for name in files), "nothing at the zip root")
        self.assertEqual(sum(name.endswith(".npcworld.json") for name in files), 1)

    def test_documents_are_the_stored_ones_with_loc_keys(self):
        self.add(npc())

        files = unzip(self.build().content)

        document = NpcDocument.model_validate_json(files[ROOT + "Npcs/guard_kim.npc.json"])
        self.assertEqual(document.nodes[0].loc_key, "npc.guard_kim.root")
        self.assertEqual(document.nodes[0].options[0].loc_key, "npc.guard_kim.root.opt_greet")
        self.assertEqual(WorldSpec.model_validate_json(files[ROOT + "WorldSpec.npcworld.json"]), spec())
        self.assertFalse(files[ROOT + "Npcs/guard_kim.npc.json"].startswith(b"\xef\xbb\xbf"))

    def test_csv_lists_every_line_once_and_quotes_safely(self):
        def tricky(data):
            data["nodes"][1]["text"] = '쉼표, "따옴표"\n줄바꿈'
            data["ambient_lines"] = [{"id": "amb_1", "text": "혼잣말"}]

        self.add(npc(change=tricky))
        self.add(npc("merchant"))
        self.add(npc("broken", failed))

        content = unzip(self.build().content)[ROOT + "Localization/strings.ko.csv"].decode("utf-8")
        rows = list(csv.reader(io.StringIO(content)))

        self.assertEqual(rows[0], ["loc_key", "ko"])
        table = dict(rows[1:])
        self.assertEqual(len(table), len(rows) - 1, "keys are unique")
        self.assertEqual(table["npc.guard_kim.bye"], '쉼표, "따옴표"\n줄바꿈')
        self.assertEqual(table["bark.guard_kim.amb_1"], "혼잣말")
        self.assertIn("npc.merchant.root.opt_key", table)
        self.assertFalse(any(key.startswith("npc.broken.") for key in table))

    def test_keys_set_by_people_survive_storage_and_export(self):
        def keyed(data):
            data["nodes"][0]["loc_key"] = "translators.greeting"
            data["nodes"][0]["options"][0]["loc_key"] = "v1.ask"

        self.add(npc(change=keyed))
        stored = self.store.get_npc(OWNER, PROJECT, "guard_kim").document
        self.assertEqual(stored.nodes[0].loc_key, "translators.greeting")
        self.assertEqual(stored.nodes[1].loc_key, "npc.guard_kim.bye", "empty keys are filled when saved")
        edited = stored.model_copy(deep=True)
        edited.nodes[1].text = "새 대사"
        self.store.save_npc(OWNER, PROJECT, edited, "r1", "")

        files = unzip(self.build().content)

        document = NpcDocument.model_validate_json(files[ROOT + "Npcs/guard_kim.npc.json"])
        self.assertEqual(
            [document.nodes[0].loc_key, document.nodes[0].options[0].loc_key],
            ["translators.greeting", "v1.ask"],
        )
        table = dict(csv.reader(io.StringIO(files[ROOT + "Localization/strings.ko.csv"].decode("utf-8"))))
        self.assertEqual(table["translators.greeting"], "root 대사")
        self.assertNotIn("npc.guard_kim.root", table)
        self.assertEqual(json.loads(files[ROOT + "npcsim-manifest.json"])["warnings"], [])

    def test_duplicate_keys_keep_the_first_row_and_are_listed(self):
        def duplicated(data):
            data["nodes"][1]["loc_key"] = "shared.line"
            data["nodes"][2]["loc_key"] = "shared.line"

        self.add(npc("alpha", duplicated))
        self.add(npc("beta", lambda data: data["nodes"][0].update(loc_key="shared.line")))

        export = self.build()
        files = unzip(export.content)

        rows = list(csv.reader(io.StringIO(files[ROOT + "Localization/strings.ko.csv"].decode("utf-8"))))
        self.assertEqual([row for row in rows if row[0] == "shared.line"], [["shared.line", "bye 대사"]])
        self.assertEqual(len(export.manifest["warnings"]), 2)
        self.assertIn("'beta'", export.manifest["warnings"][1])
        alpha = export.manifest["npcs"][0]
        self.assertEqual((alpha["npc_id"], alpha["readiness"]), ("alpha", "NEEDS_REVIEW"))
        report = json.loads(files[ROOT + "Reports/validation-report.json"])["npcs"][0]["report"]
        self.assertIn("duplicate_loc_key", [item["code"] for item in report["issue_details"]])

    def test_a_key_shared_between_npcs_lowers_each_of_them_to_needs_review(self):
        def keyed(data):
            data["nodes"][0]["loc_key"] = "shared.greeting"

        self.add(npc("alpha", keyed))
        self.add(npc("beta", keyed))
        self.add(npc("gamma"))

        export = self.build()
        files = unzip(export.content)

        self.assertEqual(
            {item["npc_id"]: item["readiness"] for item in export.manifest["npcs"]},
            {"alpha": "NEEDS_REVIEW", "beta": "NEEDS_REVIEW", "gamma": "READY"},
        )
        reports = {
            item["npc_id"]: item["report"]
            for item in json.loads(files[ROOT + "Reports/validation-report.json"])["npcs"]
        }
        for npc_id, other in (("alpha", "beta"), ("beta", "alpha")):
            report = reports[npc_id]
            self.assertEqual(
                (report["production_readiness"], report["status"], report["issue_count"], report["overall_score"]),
                ("NEEDS_REVIEW", "FAILED", 1, 85),
            )
            finding = report["issue_details"][0]
            self.assertEqual(
                (finding["severity"], finding["code"], finding["location"]),
                ("major", "duplicate_loc_key", "nodes.root"),
            )
            self.assertIn(f"NPC '{other}'", finding["message"])
            self.assertEqual(report["issues_by_severity"]["major"], report["issues"])
        self.assertEqual(reports["gamma"]["issue_count"], 0)
        readme = files[ROOT + "README.md"].decode("utf-8")
        self.assertIn("확인이 필요한 NPC: alpha, beta", readme)
        self.assertIn("`shared.greeting` (alpha, beta)", readme)
        # The keys themselves are never changed, and the table keeps the first line.
        for npc_id in ("alpha", "beta"):
            document = json.loads(files[ROOT + f"Npcs/{npc_id}.npc.json"])
            self.assertEqual(document["nodes"][0]["loc_key"], "shared.greeting")
        self.assertEqual(len(export.manifest["warnings"]), 1)
        self.assertEqual(self.build().content, export.content)

    def test_only_npcs_that_are_in_the_zip_can_share_a_key(self):
        def keyed(data):
            data["nodes"][0]["loc_key"] = "shared.greeting"

        def keyed_and_failed(data):
            keyed(data)
            failed(data)

        self.add(npc("alpha", keyed))
        self.add(npc("broken", keyed_and_failed))

        without = self.build()
        with_failed = self.build(include_failed=True)

        self.assertEqual([item["readiness"] for item in without.manifest["npcs"]], ["READY"])
        self.assertEqual(without.manifest["warnings"], [])
        self.assertNotIn("loc_key", unzip(without.content)[ROOT + "README.md"].decode("utf-8").split("## 이번 export")[1])
        self.assertEqual(
            [item["readiness"] for item in with_failed.manifest["npcs"]], ["NEEDS_REVIEW", "FAILED"]
        )

    def test_manifest_fields_and_hashes(self):
        loss = ImportLoss(location="nodes.root.options.opt_greet", node_id="root", option_id="opt_greet",
                          condition="{}", reason="r")
        self.add(npc(), import_losses=[loss])

        export = self.build()
        files = unzip(export.content)
        manifest = json.loads(files[ROOT + "npcsim-manifest.json"])

        self.assertEqual(manifest, export.manifest)
        self.assertEqual(
            (manifest["export_type"], manifest["export_format_version"], manifest["schema_version"]),
            ("npcsim.unity-export", 1, "2.0"),
        )
        self.assertEqual(manifest["generated_at"], "2026-11-29T12:34:56Z")
        self.assertEqual(
            manifest["project"], {"project_id": PROJECT, "name": "소각장 도시", "world_spec_revision": "r1"}
        )
        self.assertEqual(
            manifest["runtime"],
            {
                "package": "com.npcsim.runtime",
                "min_version": "0.1.0",
                "git_url": "https://github.com/esin3329/NPC-Simulator.git"
                "?path=/unity/com.npcsim.runtime#runtime-v0.1.0",
                "bundled_tgz": None,
            },
        )
        self.assertEqual(
            manifest["npcs"],
            [{"npc_id": "guard_kim", "revision_id": "r1", "readiness": "NEEDS_REVIEW",
              "file": "Npcs/guard_kim.npc.json", "import_losses": 1}],
        )
        self.assertEqual(manifest["skipped"], [])
        listed = {item["path"]: item["sha256"] for item in manifest["files"]}
        expected = {
            name.removeprefix(ROOT): hashlib.sha256(content).hexdigest()
            for name, content in files.items()
            if not name.endswith("npcsim-manifest.json")
        }
        self.assertEqual(listed, expected)

    def test_failed_npcs_are_skipped_with_a_reason_unless_forced(self):
        self.add(npc())
        self.add(npc("review", needs_review))
        self.add(npc("broken", failed))

        default, forced = self.build(), self.build(include_failed=True)

        self.assertEqual([item["npc_id"] for item in default.manifest["npcs"]], ["guard_kim", "review"])
        self.assertEqual(
            default.manifest["skipped"], [{"npc_id": "broken", "readiness": "FAILED", "reason": "broken_link"}]
        )
        self.assertNotIn(ROOT + "Npcs/broken.npc.json", unzip(default.content))
        report = json.loads(unzip(default.content)[ROOT + "Reports/validation-report.json"])
        self.assertEqual(
            [(item["npc_id"], item["included"]) for item in report["npcs"]],
            [("broken", False), ("guard_kim", True), ("review", True)],
        )
        self.assertIn(ROOT + "Npcs/broken.npc.json", unzip(forced.content))
        self.assertEqual(forced.manifest["skipped"], [])

    def test_readme_has_the_required_guidance(self):
        self.store.save_world_spec(OWNER, PROJECT, spec(actions=["give_item", "start_quest", "open_shop"]), "r1", "")
        self.add(npc())
        self.add(npc("broken", failed))

        readme = unzip(self.build().content)[ROOT + "README.md"].decode("utf-8")

        for required in (
            "2022.3", "Add package from git URL", "file:com.npcsim.runtime-", "Unity 프로젝트 루트",
            "NpcController", "definition", "NodeEntered", "DialogueEnded", "CanStartDialogue",
            "IActionHandler", "`open_shop`", "자동으로 지워지지 않습니다", "validation-report.json",
            "import_losses", "`npc_id`", "broken (broken_link)",
        ):
            self.assertIn(required, readme)
        self.assertEqual(re.findall(r"\{\{\w+\}\}", readme), [])
        self.assertEqual(len(re.findall(r"^## [1-7]\. ", readme, re.MULTILINE)), 7)

    def test_every_csharp_example_has_the_usings_it_needs(self):
        self.add(npc())

        readme = unzip(self.build().content)[ROOT + "README.md"].decode("utf-8")
        blocks = re.findall(r"```csharp\n(.*?)```", readme, re.DOTALL)

        self.assertTrue(blocks)
        # Types copied without their using directive fail with CS0246.
        requirements = {
            "using UnityEngine;": r"(?<![.\w])(MonoBehaviour|Debug|GameObject|ScriptableObject)\b",
            "using NpcSim;": r"(?<![.\w])(IActionHandler|ActionCall|NpcController|NpcDefinition|NpcActionRegistry)\b",
        }
        for block in blocks:
            for directive, pattern in requirements.items():
                if re.search(pattern, block):
                    self.assertIn(directive, block)
        self.assertIn("100자 이하", readme)

    def test_overlong_paths_are_refused(self):
        self.add(npc())

        with patch.object(unity_zip, "MAX_ZIP_PATH", 40), self.assertRaisesRegex(ExportNameError, "longer than 40"):
            self.build()

    def test_the_longest_ids_stay_well_inside_the_path_limit(self):
        project_id, npc_id = "p" * 48, "n" * 64
        self.store.create_project(OWNER, spec(project_id=project_id), "long")
        self.store.create_npc(OWNER, project_id, npc(npc_id))
        project, revisions = self.store.export_project(OWNER, project_id)

        files = unzip(build_unity_export(project, revisions, generated_at=WHEN).content)

        self.assertEqual(max(len(name) for name in files), 141)

    def test_a_project_name_cannot_inject_template_values(self):
        self.store.create_project(OWNER, spec(project_id="p2"), "{{git_url}}\n## 1. fake")
        project, revisions = self.store.export_project(OWNER, "p2")

        export = build_unity_export(project, revisions, generated_at=WHEN)

        first_line = unzip(export.content)["Assets/NpcSim/p2/README.md"].decode("utf-8").splitlines()[0]
        self.assertEqual(first_line, "# NPC Simulator export: {{git_url}} ## 1. fake")

    def test_export_still_refuses_stored_data_that_cannot_be_distinct_files(self):
        # Saving refuses these now; data saved before that rule must not export silently.
        self.add(npc("Guard"))
        project, (revision,) = self.store.export_project(OWNER, PROJECT)

        def as_id(npc_id):
            return replace(revision, document=revision.document.model_copy(update={"npc_id": npc_id}))

        with self.assertRaisesRegex(ExportNameError, "letter case"):
            build_unity_export(project, [revision, as_id("guard")], generated_at=WHEN)
        for reserved in ("con", "NUL", "com1"):
            with self.subTest(reserved=reserved), self.assertRaisesRegex(ExportNameError, "reserved"):
                build_unity_export(project, [as_id(reserved)], generated_at=WHEN)

    def test_an_empty_project_exports(self):
        files = unzip(self.build().content)

        self.assertIn(ROOT + "WorldSpec.npcworld.json", files)
        self.assertEqual(files[ROOT + "Localization/strings.ko.csv"], b"loc_key,ko\n")


class DeterminismTests(StoreCase):
    def setUp(self):
        super().setUp()
        for npc_id in ("zed", "alpha", "mid"):
            self.add(npc(npc_id))
        self.package = make_package(self.tmp)

    def test_same_input_and_time_give_identical_bytes(self):
        first = self.build(runtime_directory=self.package)
        os.utime(self.package / "package.json", (1_000_000_000, 1_000_000_000))

        self.assertEqual(first.content, self.build(runtime_directory=self.package).content)

    def test_only_generated_at_changes_with_time(self):
        first = unzip(self.build().content)
        later = unzip(self.build(generated_at=datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)).content)

        self.assertEqual(list(first), list(later))
        different = [name for name in first if first[name] != later[name]]
        self.assertEqual(different, [ROOT + "npcsim-manifest.json"])
        before, after = (json.loads(files[different[0]]) for files in (first, later))
        self.assertEqual({key for key in before if before[key] != after[key]}, {"generated_at"})

    def test_entries_are_sorted_with_a_fixed_time_and_mode(self):
        with zipfile.ZipFile(io.BytesIO(self.build(runtime_directory=self.package).content)) as archive:
            infos = archive.infolist()

        self.assertEqual([info.filename for info in infos], sorted(info.filename for info in infos))
        self.assertEqual({info.date_time for info in infos}, {(1980, 1, 1, 0, 0, 0)})
        self.assertEqual({(info.create_system, info.external_attr) for info in infos}, {(3, 0o100644 << 16)})


class RuntimeTarballTests(StoreCase):
    def test_tarball_is_npm_shaped_and_keeps_meta_files(self):
        version, name, content = build_runtime_tarball(make_package(self.tmp))

        with tarfile.open(fileobj=io.BytesIO(content), mode="r:gz") as archive:
            members = archive.getmembers()

        self.assertEqual((version, name), ("0.1.0", "com.npcsim.runtime-0.1.0.tgz"))
        self.assertEqual(
            [member.name for member in members],
            ["package/Runtime/NpcController.cs", "package/Runtime/NpcController.cs.meta",
             "package/Samples~/Basic/guard.npc.json", "package/package.json"],
        )
        self.assertEqual({(m.mtime, m.mode, m.uid, m.gid, m.uname) for m in members}, {(499162500, 0o644, 0, 0, "")})
        self.assertEqual(content[4:8], b"\0\0\0\0", "no time in the gzip header")
        self.assertTrue(gzip.decompress(content))

    def test_bundled_tarball_is_listed_and_outside_the_project_folder(self):
        export = self.build(runtime_directory=make_package(self.tmp))
        files = unzip(export.content)

        self.assertEqual(export.manifest["runtime"]["bundled_tgz"], "Packages/com.npcsim.runtime-0.1.0.tgz")
        self.assertIn("Packages/com.npcsim.runtime-0.1.0.tgz", files)
        self.assertNotIn("Packages/manifest.json", files)
        self.assertFalse(any("tgz" in item["path"] for item in export.manifest["files"]))
        readme = files[ROOT + "README.md"].decode("utf-8")
        self.assertIn("file:com.npcsim.runtime-0.1.0.tgz", readme)

    def test_missing_or_wrong_packages_are_errors(self):
        for label, directory in (
            ("missing", self.tmp / "nowhere"),
            ("wrong name", make_package(self.tmp / "a", name="com.example.other")),
            ("bad version", make_package(self.tmp / "b", version="../../1")),
        ):
            with self.subTest(label=label), self.assertRaises(RuntimePackageError):
                build_runtime_tarball(directory)


class ExportApiTests(unittest.TestCase):
    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.tmp = Path(tmpdir.name)
        for name, value in (("v2_store", DocumentStore(self.tmp / "store")), ("v2_limits", V2Limits())):
            state_patch = patch.object(app.state, name, value)
            state_patch.start()
            self.addCleanup(state_patch.stop)
        self.client = TestClient(app)
        created = self.client.post("/api/v2/projects", json={"name": "town", "world_spec": world_spec_data()})
        self.pid = created.json()["project_id"]
        bundle = {"bundle_type": "npcsim.project", "schema_version": "2.0", "project_name": "town",
                  "world_spec": created.json()["world_spec"],
                  "npcs": [{"document": npc().model_dump(mode="json")},
                           {"document": npc("broken", failed).model_dump(mode="json")}]}
        restored = self.client.post(f"/api/v2/projects/{self.pid}/imports", json=bundle, headers={"If-Match": "r1"})
        self.assertEqual(restored.status_code, 201, restored.text)
        self.url = f"/api/v2/projects/{self.pid}/exports/unity.zip"

    def test_download_and_query_options(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200, response.text if response.status_code != 200 else "")
        self.assertEqual(response.headers["content-type"], "application/zip")
        self.assertRegex(
            response.headers["content-disposition"],
            rf'^attachment; filename="npcsim-{self.pid}-\d{{8}}-\d{{6}}\.zip"$',
        )
        self.assertIn("no-store", response.headers["cache-control"])
        self.assertNotIn(f"Assets/NpcSim/{self.pid}/Npcs/broken.npc.json", unzip(response.content))
        forced = self.client.get(self.url, params={"include_failed": "true"})
        self.assertIn(f"Assets/NpcSim/{self.pid}/Npcs/broken.npc.json", unzip(forced.content))

    def test_another_session_cannot_export(self):
        self.assertEqual(TestClient(app).get(self.url).status_code, 404)

    def test_runtime_bundling_uses_the_configured_directory_or_answers_501(self):
        with patch.dict(os.environ, {"NPCSIM_RUNTIME_PACKAGE_DIR": str(make_package(self.tmp))}):
            bundled = self.client.get(self.url, params={"include_runtime": "true"})
        with patch.dict(os.environ, {"NPCSIM_RUNTIME_PACKAGE_DIR": str(self.tmp / "none")}), self.assertLogs(
            "npc_simulator", level="ERROR"
        ):
            unavailable = self.client.get(self.url, params={"include_runtime": "true"})

        self.assertIn("Packages/com.npcsim.runtime-0.1.0.tgz", unzip(bundled.content))
        self.assertEqual(unavailable.status_code, 501)
        self.assertNotIn(str(self.tmp), unavailable.text)

    def test_the_default_directory_bundles_the_repository_runtime_package(self):
        environment = {key: value for key, value in os.environ.items() if key != "NPCSIM_RUNTIME_PACKAGE_DIR"}
        with patch.dict(os.environ, environment, clear=True):
            response = self.client.get(self.url, params={"include_runtime": "true"})

        self.assertEqual(response.status_code, 200, response.text if response.status_code != 200 else "")
        files = unzip(response.content)
        manifest = json.loads(files[f"Assets/NpcSim/{self.pid}/npcsim-manifest.json"])
        version = json.loads(Path("unity/com.npcsim.runtime/package.json").read_text(encoding="utf-8"))["version"]
        name = f"Packages/com.npcsim.runtime-{version}.tgz"
        self.assertEqual(manifest["runtime"]["bundled_tgz"], name)
        # The export promises at least this version of the runtime.
        self.assertEqual(version, manifest["runtime"]["min_version"])
        with tarfile.open(fileobj=io.BytesIO(files[name]), mode="r:gz") as archive:
            members = set(archive.getnames())
        for required in ("package/package.json", "package/Runtime/NpcController.cs",
                         "package/Runtime/NpcController.cs.meta", "package/Editor/NpcJsonImporter.cs"):
            self.assertIn(required, members)
        self.assertTrue(all(member.startswith("package/") for member in members))
        self.assertFalse(any(member.endswith(".py") for member in members))

    def test_colliding_ids_answer_409(self):
        with patch("api_v2.build_unity_export", side_effect=ExportNameError("rename one of them")):
            response = self.client.get(self.url)

        self.assertEqual((response.status_code, response.json()["detail"]), (409, "rename one of them"))

    def test_hourly_limit_and_cpu_cap_apply(self):
        with patch.object(app.state, "v2_limits", V2Limits(rates={"exports": 1}, clock=lambda: 5.0)):
            self.assertEqual(self.client.get(self.url).status_code, 200)
            limited = self.client.get(self.url)
        busy_limits = V2Limits(max_cpu_tasks=1)
        self.assertTrue(busy_limits.cpu.acquire(blocking=False))
        with patch.object(app.state, "v2_limits", busy_limits):
            busy = self.client.get(self.url)

        self.assertEqual((limited.status_code, limited.headers["retry-after"]), (429, "3600"))
        self.assertEqual((busy.status_code, busy.headers["retry-after"]), (503, "2"))


if __name__ == "__main__":
    unittest.main()
