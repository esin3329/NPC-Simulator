import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from npcdoc.models import NpcDocument, WorldSpec
from storage import documents
from storage.documents import (
    AlreadyExistsError,
    CorruptDocumentError,
    DocumentStore,
    InvalidRequestError,
    NotFoundError,
    RevisionConflictError,
)
from tests.v2_fixtures import npc_data, world_spec_data


ALICE = "a" * 64
BOB = "b" * 64
PROJECT = "prj_incinerator"


def spec(project_id: str = PROJECT, **changes) -> WorldSpec:
    return WorldSpec.model_validate({**world_spec_data(), "project_id": project_id, **changes})


def npc(npc_id: str = "guard_kim", display_name: str = "경비병 김") -> NpcDocument:
    data = npc_data()
    data["npc_id"] = npc_id
    data["profile"]["display_name"] = display_name
    return NpcDocument.model_validate(data)


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.root = self.base / "store"
        self.store = DocumentStore(self.root)

    def files(self) -> list[str]:
        return sorted(str(path.relative_to(self.base)) for path in self.base.rglob("*") if path.is_file())


class ProjectTests(StoreTestCase):
    def test_create_read_and_revise_a_world_spec(self):
        created = self.store.create_project(ALICE, spec(), "소각장 도시")
        revised = self.store.save_world_spec(
            ALICE, PROJECT, spec(states=["Idle", "Guarded", "Trusting", "Hostile"]), "r1", "add Hostile"
        )

        project = DocumentStore(self.root).get_project(ALICE, PROJECT)  # survives a restart

        self.assertEqual((created.world_spec.revision_id, created.world_spec.parent_revision_id), ("r1", None))
        self.assertEqual((revised.revision_id, revised.parent_revision_id, revised.reason), ("r2", "r1", "add Hostile"))
        self.assertEqual(project.name, "소각장 도시")
        self.assertEqual(project.created_at, created.created_at)
        self.assertEqual(project.world_spec, revised)
        self.assertEqual(len(self.store.get_world_spec(ALICE, PROJECT, "r1").document.states), 3)

    def test_duplicates_conflicts_and_mismatched_ids_are_rejected(self):
        self.store.create_project(ALICE, spec(), "one")

        with self.assertRaises(AlreadyExistsError):
            self.store.create_project(ALICE, spec(), "two")
        with self.assertRaises(ValueError):
            self.store.save_world_spec(ALICE, PROJECT, spec("other"), "r1", "")
        self.store.save_world_spec(ALICE, PROJECT, spec(), "r1", "")
        with self.assertRaises(RevisionConflictError) as raised:
            self.store.save_world_spec(ALICE, PROJECT, spec(), "r1", "stale")
        self.assertEqual(raised.exception.latest_revision_id, "r2")
        self.assertEqual(self.store.get_project(ALICE, PROJECT).name, "one")

    def test_list_projects(self):
        for project_id in ("beta", "alpha"):
            self.store.create_project(ALICE, spec(project_id), project_id.title())

        self.assertEqual({item.project_id for item in self.store.list_projects(ALICE)}, {"alpha", "beta"})
        self.assertEqual(self.store.list_projects(BOB), [])

    def test_names_and_reasons_are_limited(self):
        for name in ("", "   ", "x" * 201, None):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.store.create_project(ALICE, spec(), name)
        self.store.create_project(ALICE, spec(), "ok")
        with self.assertRaises(ValueError):
            self.store.save_world_spec(ALICE, PROJECT, spec(), "r1", "x" * 501)
        self.assertEqual(len(self.files()), 1)


class NpcTests(StoreTestCase):
    def setUp(self):
        super().setUp()
        self.store.create_project(ALICE, spec(), "project")

    def test_revisions_keep_full_snapshots_with_their_parent_and_reason(self):
        report = {"production_readiness": "READY"}
        self.store.create_npc(ALICE, PROJECT, npc(), validation=report)
        self.store.save_npc(ALICE, PROJECT, npc(display_name="수정"), "r1", "rename")

        history = DocumentStore(self.root).list_npc_revisions(ALICE, PROJECT, "guard_kim")

        self.assertEqual(
            [(item.revision_id, item.parent_revision_id, item.reason) for item in history],
            [("r1", None, "created"), ("r2", "r1", "rename")],
        )
        self.assertEqual([item.document.profile.display_name for item in history], ["경비병 김", "수정"])
        self.assertEqual(history[0].validation, report)
        self.assertIsNone(history[1].validation)
        self.assertEqual(self.store.get_npc(ALICE, PROJECT, "guard_kim"), history[1])
        self.assertEqual(self.store.list_npcs(ALICE, PROJECT), [history[1]])

    def test_more_than_nine_revisions_are_ordered_by_number(self):
        self.store.create_npc(ALICE, PROJECT, npc())
        for number in range(1, 12):
            self.store.save_npc(ALICE, PROJECT, npc(display_name=str(number)), f"r{number}", "")

        self.assertEqual(self.store.get_npc(ALICE, PROJECT, "guard_kim").revision_id, "r12")

    def test_stale_base_revision_is_refused_without_writing(self):
        self.store.create_npc(ALICE, PROJECT, npc())
        self.store.save_npc(ALICE, PROJECT, npc(display_name="first"), "r1", "")
        before = self.files()

        for base in ("r1", "r3", "", "latest"):
            with self.subTest(base=base), self.assertRaises(RevisionConflictError):
                self.store.save_npc(ALICE, PROJECT, npc(display_name="second"), base, "")

        self.assertEqual(self.files(), before)

    def test_create_twice_and_save_before_create(self):
        with self.assertRaises(NotFoundError):
            self.store.save_npc(ALICE, PROJECT, npc(), "r1", "")
        self.store.create_npc(ALICE, PROJECT, npc())
        with self.assertRaises(AlreadyExistsError):
            self.store.create_npc(ALICE, PROJECT, npc())

    def test_world_spec_references_are_checked_but_broken_links_are_stored(self):
        invalid = npc()
        invalid.nodes[1].state_context = "Angry"
        with self.assertRaises(ValidationError):
            self.store.create_npc(ALICE, PROJECT, invalid)
        self.assertEqual(self.store.list_npcs(ALICE, PROJECT), [])

        broken = npc()
        broken.nodes[0].options[0].next_node_id = "removed"
        self.assertEqual(self.store.create_npc(ALICE, PROJECT, broken).revision_id, "r1")

    def test_old_revisions_stay_readable_after_the_world_spec_changes(self):
        self.store.create_npc(ALICE, PROJECT, npc())
        self.store.save_world_spec(ALICE, PROJECT, spec(states=["Idle", "Guarded"]), "r1", "drop Trusting")

        self.assertEqual(self.store.get_npc(ALICE, PROJECT, "guard_kim").revision_id, "r1")
        with self.assertRaises(ValidationError):
            self.store.save_npc(ALICE, PROJECT, npc(), "r1", "uses a dropped state")

    def test_concurrent_saves_from_one_base_let_exactly_one_win(self):
        self.store.create_npc(ALICE, PROJECT, npc())
        barrier = threading.Barrier(12)
        outcomes = []

        def save(index):
            store = DocumentStore(self.root)
            barrier.wait()
            try:
                store.save_npc(ALICE, PROJECT, npc(display_name=f"writer {index}"), "r1", "")
                outcomes.append("saved")
            except RevisionConflictError:
                outcomes.append("conflict")

        threads = [threading.Thread(target=save, args=(index,)) for index in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        self.assertEqual(sorted(outcomes), ["conflict"] * 11 + ["saved"])
        self.assertEqual(len(self.store.list_npc_revisions(ALICE, PROJECT, "guard_kim")), 2)


class OwnerIsolationTests(StoreTestCase):
    def setUp(self):
        super().setUp()
        self.store.create_project(ALICE, spec(), "alice project")
        self.store.create_npc(ALICE, PROJECT, npc())

    def test_another_owner_cannot_read_list_or_write(self):
        before = self.files()
        attempts = {
            "get_project": lambda: self.store.get_project(BOB, PROJECT),
            "get_world_spec": lambda: self.store.get_world_spec(BOB, PROJECT),
            "save_world_spec": lambda: self.store.save_world_spec(BOB, PROJECT, spec(), "r1", ""),
            "create_npc": lambda: self.store.create_npc(BOB, PROJECT, npc("intruder")),
            "save_npc": lambda: self.store.save_npc(BOB, PROJECT, npc(), "r1", ""),
            "get_npc": lambda: self.store.get_npc(BOB, PROJECT, "guard_kim"),
            "get_npc_revision": lambda: self.store.get_npc(BOB, PROJECT, "guard_kim", "r1"),
            "list_npc_revisions": lambda: self.store.list_npc_revisions(BOB, PROJECT, "guard_kim"),
            "list_npcs": lambda: self.store.list_npcs(BOB, PROJECT),
        }
        for label, attempt in attempts.items():
            with self.subTest(label=label), self.assertRaises(NotFoundError) as raised:
                attempt()
            self.assertNotIn("alice", str(raised.exception))

        self.assertEqual(self.store.list_projects(BOB), [])
        self.assertEqual(self.files(), before)

    def test_the_same_ids_are_independent_per_owner(self):
        self.store.create_project(BOB, spec(), "bob project")
        self.store.create_npc(BOB, PROJECT, npc(display_name="bob's guard"))

        self.assertEqual(self.store.get_project(ALICE, PROJECT).name, "alice project")
        self.assertEqual(self.store.get_npc(ALICE, PROJECT, "guard_kim").document.profile.display_name, "경비병 김")
        self.assertEqual(len(self.store.list_projects(BOB)), 1)

    def test_a_missing_owner_is_an_error_not_a_shared_view(self):
        for owner in (None, ""):
            with self.subTest(owner=owner):
                with self.assertRaises(ValueError):
                    self.store.list_projects(owner)
                with self.assertRaises(ValueError):
                    self.store.get_npc(owner, PROJECT, "guard_kim")

    def test_hostile_ids_are_reported_as_not_found(self):
        for bad in ("..", "../..", "a/b", "a\\b", "", "x.y", "C:", "i-guard_kim", "r1/../r1"):
            attempts = {
                "project_id": lambda: self.store.get_project(ALICE, bad),
                "npc project_id": lambda: self.store.get_npc(ALICE, bad, "guard_kim"),
                "npc_id": lambda: self.store.get_npc(ALICE, PROJECT, bad),
                "revision_id": lambda: self.store.get_npc(ALICE, PROJECT, "guard_kim", bad),
            }
            for label, attempt in attempts.items():
                with self.subTest(bad=bad, label=label), self.assertRaises(NotFoundError):
                    attempt()
        for bad in (None, 5):
            with self.subTest(bad=bad), self.assertRaises(NotFoundError):
                self.store.get_project(ALICE, bad)

    def test_a_hostile_owner_id_stays_inside_the_store(self):
        self.store.create_project("../../escape", spec(), "traversal owner")

        for name in self.files():
            self.assertEqual(Path(name).parts[0], "store", name)
        self.assertEqual(len(self.store.list_projects("../../escape")), 1)


class FileNameTests(StoreTestCase):
    def test_stored_ids_differing_only_in_case_do_not_share_files(self):
        # Creating refuses such project ids now; data saved before that must stay apart.
        with patch.object(DocumentStore, "_case_variants", return_value=[]):
            for project_id in ("Town", "town", "TOWN"):
                self.store.create_project(ALICE, spec(project_id), project_id)
        self.store.create_npc(ALICE, "town", npc("Guard"))
        self.store.create_npc(ALICE, "TOWN", npc("guard"))

        self.assertEqual({item.name for item in self.store.list_projects(ALICE)}, {"Town", "town", "TOWN"})
        self.assertEqual([item.document.npc_id for item in self.store.list_npcs(ALICE, "town")], ["Guard"])
        self.assertEqual(self.store.list_npcs(ALICE, "Town"), [])
        names = [path.name for path in self.root.rglob("*") if path.is_dir()]
        self.assertTrue(all(name == name.lower() for name in names))

    def test_npc_ids_that_differ_only_in_case_are_refused_in_a_project(self):
        self.store.create_project(ALICE, spec("town"), "town")
        self.store.create_npc(ALICE, "town", npc("Guard"))
        before = self.files()

        with self.assertRaisesRegex(InvalidRequestError, "letter case"):
            self.store.create_npc(ALICE, "town", npc("guard"))
        with self.assertRaisesRegex(InvalidRequestError, "letter case"):
            self.store.restore_project(ALICE, spec("fresh"), "x", [npc("a"), npc("A")])
        self.assertEqual(self.files(), before)
        with self.assertRaises(AlreadyExistsError):
            self.store.create_npc(ALICE, "town", npc("Guard"))

    def test_windows_reserved_names_are_refused_when_saving(self):
        self.store.create_project(ALICE, spec("town"), "town")
        before = self.files()
        for reserved in ("con", "PRN", "aux", "Nul", "com1", "com9", "lpt1", "LPT9"):
            for attempt in (
                lambda: self.store.create_project(ALICE, spec(reserved), "x"),
                lambda: self.store.create_npc(ALICE, "town", npc(reserved)),
                lambda: self.store.restore_project(ALICE, spec(reserved), "x", []),
                lambda: self.store.restore_project(ALICE, spec("fresh"), "x", [npc(reserved)]),
            ):
                with self.subTest(reserved=reserved), self.assertRaisesRegex(InvalidRequestError, "reserved"):
                    attempt()
        self.assertEqual(self.files(), before)
        for allowed in ("com0", "com10", "console", "nul_1"):
            self.store.create_npc(ALICE, "town", npc(allowed))

    def test_longest_ids_give_short_paths(self):
        project_id, npc_id = "P" * 48, "n" * 64
        self.store.create_project(ALICE, spec(project_id), "long")
        self.store.create_npc(ALICE, project_id, npc(npc_id))

        self.assertEqual(self.store.get_npc(ALICE, project_id, npc_id).document.npc_id, npc_id)
        longest = max(len(str(path.relative_to(self.root))) for path in self.root.rglob("*"))
        self.assertLessEqual(longest, 160)
        for build in (lambda: spec("p" * 49), lambda: npc("n" * 65)):
            with self.assertRaises(ValidationError):
                build()

    def test_a_short_id_cannot_imitate_a_hashed_name(self):
        hashed = documents._safe_name("Guard")
        self.assertTrue(hashed.startswith("h-guard-"))
        self.assertNotEqual(documents._safe_name(hashed[2:].replace("-", "_")), hashed)


class FailureTests(StoreTestCase):
    def setUp(self):
        super().setUp()
        self.store.create_project(ALICE, spec(), "project")
        self.store.create_npc(ALICE, PROJECT, npc())

    def npc_file(self, number: int) -> Path:
        return next(self.root.rglob("npcs/*/r1.json")).parent / f"r{number}.json"

    def test_a_failed_write_leaves_no_revision_or_temporary_file(self):
        before = self.files()
        for target in ("replace", "fsync"):
            with self.subTest(target=target):
                with patch.object(documents.os, target, side_effect=OSError("disk full")):
                    with self.assertRaises(OSError):
                        self.store.save_npc(ALICE, PROJECT, npc(display_name="lost"), "r1", "")
                self.assertEqual(self.files(), before)
        self.assertEqual(self.store.save_npc(ALICE, PROJECT, npc(), "r1", "").revision_id, "r2")

    def test_unserializable_content_writes_nothing(self):
        before = self.files()
        for validation in ({"score": float("nan")}, {"bad": object()}, {"text": "\ud800"}):
            with self.subTest(validation=str(validation)[:30]), self.assertRaises((TypeError, ValueError)):
                self.store.save_npc(ALICE, PROJECT, npc(), "r1", "", validation=validation)
        self.assertEqual(self.files(), before)

    def test_leftover_temporary_files_are_ignored(self):
        (self.npc_file(1).parent / ".abc123.tmp").write_text("{partial", encoding="utf-8")

        self.assertEqual(self.store.get_npc(ALICE, PROJECT, "guard_kim").revision_id, "r1")

    def test_a_damaged_latest_revision_is_an_error_not_a_silent_rollback(self):
        for content in ("{not json", "[]", json.dumps({"revision_id": "r2"})):
            with self.subTest(content=content):
                self.npc_file(2).write_text(content, encoding="utf-8")
                with self.assertRaises(CorruptDocumentError):
                    self.store.get_npc(ALICE, PROJECT, "guard_kim")
                with self.assertRaises(CorruptDocumentError):
                    self.store.save_npc(ALICE, PROJECT, npc(), "r1", "would drop r2")
                with self.assertLogs("npc_simulator", level="WARNING"):
                    self.assertEqual(self.store.list_npcs(ALICE, PROJECT), [])
        self.assertEqual(self.store.get_npc(ALICE, PROJECT, "guard_kim", "r1").revision_id, "r1")

    def test_a_file_holding_another_id_is_rejected(self):
        record = json.loads(self.npc_file(1).read_text(encoding="utf-8"))
        record["document"]["npc_id"] = "someone_else"
        self.npc_file(1).write_text(json.dumps(record), encoding="utf-8")

        with self.assertRaises(CorruptDocumentError):
            self.store.get_npc(ALICE, PROJECT, "guard_kim")


if __name__ == "__main__":
    unittest.main()
