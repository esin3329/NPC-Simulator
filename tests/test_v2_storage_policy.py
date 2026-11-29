"""Quotas, pruning, deletion and restore. The same contract runs on files and in memory."""

import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from npcdoc.losses import ImportLoss
from storage import documents
from storage.documents import (
    FILE_POLICY,
    MEMORY_POLICY,
    AlreadyExistsError,
    DocumentStore,
    DocumentTooLargeError,
    MemoryBackend,
    NotFoundError,
    QuotaExceededError,
    RevisionConflictError,
    StorageFullError,
)
from tests.test_v2_storage import ALICE, BOB, PROJECT, npc, spec


MB = 1024 * 1024


def loss(option_id: str = "opt_greet") -> ImportLoss:
    return ImportLoss(
        location=f"nodes.root.options.{option_id}", node_id="root", option_id=option_id, condition="{}", reason="r"
    )


class PolicyDefaultsTests(unittest.TestCase):
    def test_defaults_match_the_design(self):
        self.assertEqual(
            (FILE_POLICY.max_projects, FILE_POLICY.max_npcs_per_project, FILE_POLICY.max_revisions,
             FILE_POLICY.max_owner_bytes, FILE_POLICY.max_document_bytes),
            (20, 100, 50, 50 * MB, 2 * MB),
        )
        self.assertEqual(
            (MEMORY_POLICY.max_projects, MEMORY_POLICY.max_npcs_per_project, MEMORY_POLICY.max_revisions,
             MEMORY_POLICY.max_owner_bytes, MEMORY_POLICY.max_document_bytes),
            (5, 20, 10, 10 * MB, 2 * MB),
        )
        self.assertEqual(documents.MEMORY_TTL_SECONDS, 86_400)
        self.assertEqual(DocumentStore(backend=MemoryBackend()).policy, MEMORY_POLICY)
        self.assertEqual(DocumentStore(Path("unused")).policy, FILE_POLICY)


class _Contract:
    """Mixed into one TestCase per backend; `new_backend` is provided by the subclass."""

    def setUp(self):
        self.backend = self.new_backend()

    def store(self, **limits) -> DocumentStore:
        base = replace(FILE_POLICY, **limits)
        return DocumentStore(policy=base, backend=self.backend)

    def seeded(self, **limits) -> DocumentStore:
        store = self.store(**limits)
        store.create_project(ALICE, spec(), "project")
        store.create_npc(ALICE, PROJECT, npc())
        return store

    def test_project_limit_says_what_to_delete_and_delete_frees_it(self):
        store = self.store(max_projects=2)
        for project_id in ("a", "b"):
            store.create_project(ALICE, spec(project_id), project_id)

        with self.assertRaisesRegex(QuotaExceededError, "Delete a project"):
            store.create_project(ALICE, spec("c"), "c")
        store.create_project(BOB, spec("c"), "limits are per owner")
        store.delete_project(ALICE, "a")
        store.create_project(ALICE, spec("c"), "c")

        self.assertEqual({item.project_id for item in store.list_projects(ALICE)}, {"b", "c"})

    def test_concurrent_creation_cannot_pass_the_limit(self):
        store = self.store(max_projects=3)
        barrier = threading.Barrier(10)
        outcomes = []

        def create(index):
            barrier.wait()
            try:
                store.create_project(ALICE, spec(f"p{index}"), "x")
                outcomes.append("ok")
            except QuotaExceededError:
                outcomes.append("quota")

        threads = [threading.Thread(target=create, args=(index,)) for index in range(10)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        self.assertEqual(sorted(outcomes), ["ok"] * 3 + ["quota"] * 7)
        self.assertEqual(len(store.list_projects(ALICE)), 3)

    def test_npc_limit_and_delete(self):
        store = self.seeded(max_npcs_per_project=2)
        store.create_npc(ALICE, PROJECT, npc("second"))

        with self.assertRaisesRegex(QuotaExceededError, "Delete an NPC"):
            store.create_npc(ALICE, PROJECT, npc("third"))
        store.delete_npc(ALICE, PROJECT, "second")
        store.create_npc(ALICE, PROJECT, npc("third"))

        self.assertEqual([item.document.npc_id for item in store.list_npcs(ALICE, PROJECT)], ["guard_kim", "third"])
        with self.assertRaises(NotFoundError):
            store.get_npc(ALICE, PROJECT, "second")

    def test_deleting_needs_the_owner_and_an_existing_target(self):
        store = self.seeded()
        for attempt in (
            lambda: store.delete_project(BOB, PROJECT),
            lambda: store.delete_npc(BOB, PROJECT, "guard_kim"),
            lambda: store.delete_npc(ALICE, PROJECT, "nobody"),
            lambda: store.delete_project(ALICE, "nothing"),
        ):
            with self.assertRaises(NotFoundError):
                attempt()
        self.assertEqual(len(store.list_npcs(ALICE, PROJECT)), 1)

        store.delete_project(ALICE, PROJECT)

        self.assertEqual(store.list_projects(ALICE), [])
        with self.assertRaises(NotFoundError):
            store.get_npc(ALICE, PROJECT, "guard_kim")
        store.create_project(ALICE, spec(), "again")
        self.assertEqual(store.list_npcs(ALICE, PROJECT), [])

    def test_old_revisions_are_pruned_but_the_first_and_latest_stay(self):
        store = self.seeded(max_revisions=3)
        for number in range(1, 7):
            store.save_npc(ALICE, PROJECT, npc(display_name=str(number)), f"r{number}", "")
            store.save_world_spec(ALICE, PROJECT, spec(), f"r{number}", "")

        kept = [item.revision_id for item in store.list_npc_revisions(ALICE, PROJECT, "guard_kim")]

        self.assertEqual(kept, ["r1", "r6", "r7"])
        with self.assertRaises(NotFoundError):
            store.get_npc(ALICE, PROJECT, "guard_kim", "r3")
        self.assertEqual(store.get_npc(ALICE, PROJECT, "guard_kim").parent_revision_id, "r6")
        project = store.get_project(ALICE, PROJECT)
        self.assertEqual((project.name, project.world_spec.revision_id), ("project", "r7"))
        self.assertEqual(project.created_at, store.get_world_spec(ALICE, PROJECT, "r1").created_at)

    def test_a_document_over_the_size_limit_is_refused_without_writing(self):
        store = self.seeded(max_document_bytes=4000)
        usage = self.backend.usage((documents._owner_name(ALICE),))
        large = npc()
        large.nodes[1].text = "가" * 2000  # 3 bytes per character in UTF-8

        with self.assertRaisesRegex(DocumentTooLargeError, "Remove nodes"):
            store.save_npc(ALICE, PROJECT, large, "r1", "")

        self.assertEqual(self.backend.usage((documents._owner_name(ALICE),)), usage)

    def test_the_owner_total_is_limited_and_pruning_counts_toward_room(self):
        store = self.seeded(max_revisions=2)
        owner = (documents._owner_name(ALICE),)
        store.save_npc(ALICE, PROJECT, npc(), "r1", "")
        full = self.backend.usage(owner)

        tight = self.store(max_revisions=2, max_owner_bytes=full + 200)
        with self.assertRaisesRegex(DocumentTooLargeError, "Delete an NPC or a project"):
            tight.create_npc(ALICE, PROJECT, npc("another"))
        # A new revision replaces a pruned one of the same size, so editing still works.
        self.assertEqual(tight.save_npc(ALICE, PROJECT, npc(), "r2", "").revision_id, "r3")
        tight.create_project(BOB, spec(), "totals are per owner")

    def test_create_npc_with_a_new_world_spec_is_all_or_nothing(self):
        store = self.seeded()
        extended = spec(states=["Idle", "Guarded", "Trusting", "Angry"])
        angry = npc("angry")
        angry.nodes[1].state_context = "Angry"

        with self.assertRaises(RevisionConflictError):
            store.create_npc(ALICE, PROJECT, angry, world_spec=extended, base_world_spec_revision="r9")
        with self.assertRaises(AlreadyExistsError):
            store.create_npc(ALICE, PROJECT, npc(), world_spec=extended, base_world_spec_revision="r1")
        with self.assertRaises(ValidationError):
            store.create_npc(ALICE, PROJECT, angry)
        self.assertEqual(store.get_project(ALICE, PROJECT).world_spec.revision_id, "r1")

        store.create_npc(ALICE, PROJECT, angry, world_spec=extended, base_world_spec_revision="r1")

        self.assertEqual(store.get_project(ALICE, PROJECT).world_spec.revision_id, "r2")

    def test_restore_into_a_new_project_keeps_documents_and_losses(self):
        store = self.store()
        stale = npc("stale")
        stale.nodes[1].state_context = "Removed"  # saved before the WorldSpec dropped it

        store.restore_project(ALICE, spec(), "restored", [npc(), stale], {"guard_kim": [loss()]})

        self.assertEqual([item.document.npc_id for item in store.list_npcs(ALICE, PROJECT)], ["guard_kim", "stale"])
        self.assertEqual(store.get_npc(ALICE, PROJECT, "guard_kim").import_losses, [loss()])
        self.assertEqual(store.get_npc(ALICE, PROJECT, "stale").import_losses, [])

    def test_restore_into_an_empty_project_but_never_over_npcs(self):
        store = self.store()
        store.create_project(ALICE, spec(), "empty")

        with self.assertRaises(documents.PreconditionRequiredError):
            store.restore_project(ALICE, spec(), "restored", [npc()])
        with self.assertRaises(RevisionConflictError):
            store.restore_project(ALICE, spec(), "restored", [npc()], expected_revision="r9")
        self.assertEqual(store.get_project(ALICE, PROJECT).name, "empty")

        project = store.restore_project(ALICE, spec(), "restored", [npc()], expected_revision="r1")

        self.assertEqual((project.name, project.world_spec.revision_id), ("restored", "r2"))
        with self.assertRaises(AlreadyExistsError):
            store.restore_project(ALICE, spec(), "again", [npc("other")])
        self.assertEqual(len(store.list_npcs(ALICE, PROJECT)), 1)

    def test_a_restore_that_does_not_fit_writes_nothing(self):
        cases = (
            ({"max_npcs_per_project": 1}, [npc(), npc("b")], QuotaExceededError),
            ({"max_owner_bytes": 100}, [npc()], DocumentTooLargeError),
            ({}, [npc(), npc()], ValueError),
        )
        for limits, documents_to_restore, expected in cases:
            with self.subTest(limits=limits):
                store = self.store(**limits)
                with self.assertRaises(expected):
                    store.restore_project(ALICE, spec(), "x", documents_to_restore)
                self.assertEqual(store.list_projects(ALICE), [])
                self.assertEqual(self.backend.usage((documents._owner_name(ALICE),)), 0)

    def test_a_failure_part_way_through_a_multi_write_is_rolled_back(self):
        store = self.store()
        create = self.backend.create
        calls = []

        def failing(key, number, content):
            calls.append(key)
            if len(calls) == 3:
                raise OSError("disk full")
            create(key, number, content)

        with patch.object(self.backend, "create", side_effect=failing), self.assertRaises(OSError):
            store.restore_project(ALICE, spec(), "x", [npc(), npc("b"), npc("c")])

        self.assertEqual(store.list_projects(ALICE), [])
        self.assertEqual(self.backend.usage((documents._owner_name(ALICE),)), 0)
        store.restore_project(ALICE, spec(), "x", [npc()])

    def test_losses_are_carried_to_later_revisions_until_resolved(self):
        store = self.store()
        store.create_project(ALICE, spec(), "p")
        store.create_npc(ALICE, PROJECT, npc(), import_losses=[loss()])

        second = store.save_npc(ALICE, PROJECT, npc(display_name="edit"), "r1", "")
        resolved = npc()
        resolved.nodes[0].options.pop(0)
        resolved.nodes[0].options[0].conditions = []
        third = store.save_npc(ALICE, PROJECT, resolved, "r2", "")

        self.assertEqual(second.import_losses, [loss()])
        self.assertEqual(third.import_losses, [])
        self.assertEqual(store.get_npc(ALICE, PROJECT, "guard_kim", "r2").import_losses, [loss()])


class FileContractTests(_Contract, unittest.TestCase):
    def new_backend(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        return documents.FileBackend(Path(tmpdir.name))


class MemoryContractTests(_Contract, unittest.TestCase):
    def new_backend(self):
        return MemoryBackend()


class MemoryModeTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.backend = MemoryBackend(ttl_seconds=100, clock=lambda: self.now)
        self.store = DocumentStore(backend=self.backend)
        self.store.create_project(ALICE, spec(), "alice")
        self.store.create_npc(ALICE, PROJECT, npc())

    def test_mode_and_nothing_on_disk(self):
        with patch.object(documents.os, "replace") as replace_file, patch("builtins.open") as open_file:
            self.store.save_npc(ALICE, PROJECT, npc(), "r1", "")

        self.assertEqual(self.store.mode, "memory")
        replace_file.assert_not_called()
        open_file.assert_not_called()

    def test_idle_data_expires_after_the_ttl(self):
        self.now += 100

        self.assertEqual(self.store.list_projects(ALICE), [])
        with self.assertRaises(NotFoundError):
            self.store.get_npc(ALICE, PROJECT, "guard_kim")
        self.assertEqual(self.backend._total, 0)

    def test_every_access_restarts_the_ttl(self):
        for _ in range(5):
            self.now += 99
            self.assertEqual(len(self.store.list_npcs(ALICE, PROJECT)), 1)

        self.now += 101
        self.assertEqual(self.store.list_projects(ALICE), [])

    def test_idle_owners_are_swept_even_if_they_never_return(self):
        self.now += 90
        self.store.create_project(BOB, spec(), "bob")
        self.now += 70  # Alice has been idle for 160 seconds, Bob for 70.

        self.store.list_projects(BOB)

        self.assertEqual(len(self.backend._owners), 1)
        self.assertEqual(len(self.store.list_projects(BOB)), 1)

    def test_reading_as_a_stranger_stores_nothing(self):
        for number in range(50):
            self.store.list_projects(f"visitor-{number}")

        self.assertEqual(len(self.backend._owners), 1)
        self.assertEqual(len(self.backend._last_access), 1)

    def test_the_server_total_is_capped_and_expiry_makes_room(self):
        self.backend.max_total_bytes = self.backend._total + 100

        with self.assertRaisesRegex(StorageFullError, "Download your project bundle"):
            self.store.create_project(BOB, spec(), "no room")
        self.assertEqual(self.store.list_projects(BOB), [])
        self.now += 100
        self.backend.max_total_bytes = 10_000
        self.store.create_project(BOB, spec(), "room again")

    def test_byte_accounting_returns_to_zero_after_deletes(self):
        for number in range(1, 15):
            self.store.save_npc(ALICE, PROJECT, npc(), f"r{number}", "")
        self.store.delete_project(ALICE, PROJECT)

        self.assertEqual(self.backend._total, 0)
        self.assertEqual(self.backend._owners, {})


if __name__ == "__main__":
    unittest.main()
