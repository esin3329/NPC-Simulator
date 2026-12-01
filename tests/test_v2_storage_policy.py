"""Quotas, pruning, deletion and restore. The same contract runs on files and in memory."""

import json
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from npcdoc.losses import ImportLoss
from storage import documents
from validation import report as validation_report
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

    def test_a_bundle_taken_at_the_owner_limit_can_be_restored(self):
        store = self.store()
        store.create_project(ALICE, spec(), "p")
        for npc_id in ("a", "b", "c"):
            store.create_npc(ALICE, PROJECT, npc(npc_id))
        used = self.backend.usage((documents._owner_name(ALICE),))
        project, revisions = store.export_project(ALICE, PROJECT)
        store.delete_project(ALICE, PROJECT)

        # Only the small, fixed-size creation time field can differ between the two.
        self.store(max_owner_bytes=used).restore_project(
            ALICE, project.world_spec.document, project.name, [item.document for item in revisions]
        )

        self.assertEqual(len(store.list_npcs(ALICE, PROJECT)), 3)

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


# Restores two NPCs into an existing project in a process that dies part way. os._exit runs
# no `except` or `finally`, like a killed process.
KILLED_RESTORE = """
import os, sys
from pathlib import Path
from storage import documents
from tests.test_v2_storage import ALICE, npc, spec

root, when = Path(sys.argv[1]), sys.argv[2]
if when == "after the commit":
    commit = documents.DocumentStore._commit
    def dying_commit(self, *args):
        commit(self, *args)
        os._exit(7)
    documents.DocumentStore._commit = dying_commit
else:
    create, written = documents.FileBackend.create, []
    def dying_create(self, key, number, content):
        if len(written) == int(when):
            os._exit(7)
        written.append(key)
        create(self, key, number, content)
    documents.FileBackend.create = dying_create
documents.DocumentStore(root).restore_project(
    ALICE, spec(), "restored", [npc("a"), npc("b")], expected_revision="r1"
)
"""


class InterruptedRestoreTests(unittest.TestCase):
    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.root = Path(tmpdir.name)
        self.store = DocumentStore(self.root)
        self.store.create_project(ALICE, spec(), "before")

    def kill_a_restore(self, when):
        result = subprocess.run(
            [sys.executable, "-c", KILLED_RESTORE, str(self.root), str(when)],
            cwd=Path(__file__).resolve().parent.parent, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 7, result.stderr)

    def restart(self) -> DocumentStore:
        store = DocumentStore(self.root)
        store.cleanup_orphans()
        return store

    def state(self, store):
        project = store.get_project(ALICE, PROJECT)
        npcs = [item.document.npc_id for item in store.list_npcs(ALICE, PROJECT)]
        return project.name, project.world_spec.revision_id, npcs

    def retry(self, store):
        store.restore_project(ALICE, spec(), "restored", [npc("a"), npc("b")], expected_revision="r1")
        self.assertEqual(self.state(store), ("restored", "r2", ["a", "b"]))

    def test_a_restart_undoes_a_restore_that_died_part_way_and_it_can_be_retried(self):
        for written in (0, 1, 2):  # 2: every NPC, but not yet the WorldSpec
            with self.subTest(files_written=written):
                self.kill_a_restore(written)

                store = self.restart()

                self.assertEqual(self.state(store), ("before", "r1", []))
                self.retry(store)
                self.assertEqual(list(self.root.rglob(".restore-pending*")), [])
                store.delete_project(ALICE, PROJECT)
                self.store.create_project(ALICE, spec(), "before")

    def test_a_retry_also_works_when_the_startup_cleanup_did_not_run(self):
        self.kill_a_restore(1)

        self.retry(DocumentStore(self.root))

    def test_a_restore_that_died_after_its_last_write_is_kept(self):
        self.kill_a_restore("after the commit")

        store = self.restart()

        self.assertEqual(self.state(store), ("restored", "r2", ["a", "b"]))
        self.assertEqual(list(self.root.rglob(".restore-pending*")), [])

    def test_recovery_never_removes_what_the_user_made_afterwards(self):
        # The cleanup could not run at once, and the user worked on the half-restored project.
        def edit(store):
            current = store.get_npc(ALICE, PROJECT, "a")
            store.save_npc(ALICE, PROJECT, current.document, "r1", "my edit")
            return ["a"]

        def replace_npc(store):
            store.delete_npc(ALICE, PROJECT, "a")
            store.create_npc(ALICE, PROJECT, npc("a", "내가 만든 NPC"))
            return ["a"]

        def new_npc(store):
            store.create_npc(ALICE, PROJECT, npc("mine"))
            return ["mine"]

        def new_world_spec(store):
            store.save_world_spec(ALICE, PROJECT, spec(), "r1", "my change")
            return ["a", "b"]  # a newer WorldSpec: nothing is touched any more

        for action in (edit, replace_npc, new_npc, new_world_spec):
            with self.subTest(action=action.__name__):
                self.kill_a_restore(2 if action is new_world_spec else 1)
                expected = action(DocumentStore(self.root))

                store = self.restart()

                self.assertEqual(self.state(store)[2], expected)
                store.delete_project(ALICE, PROJECT)
                self.store.create_project(ALICE, spec(), "before")

    def test_a_damaged_restore_marker_removes_nothing(self):
        self.kill_a_restore(2)
        next(self.root.rglob(".restore-pending")).write_text("{broken", encoding="utf-8")

        with self.assertLogs("npc_simulator", level="WARNING"):
            store = self.restart()

        self.assertEqual(self.state(store)[2], ["a", "b"])


class CrashSafetyTests(unittest.TestCase):
    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.root = Path(tmpdir.name)
        self.store = DocumentStore(self.root)

    def files(self):
        return sorted(path.relative_to(self.root).as_posix() for path in self.root.rglob("*.json"))

    def leave_orphan(self) -> Path:
        """What a process killed during a restore leaves: NPCs but no WorldSpec revision."""
        self.store.restore_project(ALICE, spec(), "half", [npc("leftover")])
        owner = self.root / documents._owner_name(ALICE)
        spec_file = owner / "projects" / documents._safe_name(PROJECT) / "world-spec" / "r1.json"
        spec_file.unlink()
        return spec_file.parent.parent

    def test_restore_writes_the_world_spec_last(self):
        written = []
        create = self.store.backend.create
        with patch.object(
            self.store.backend, "create", side_effect=lambda key, *rest: (written.append(key[-1]), create(key, *rest))
        ):
            self.store.restore_project(ALICE, spec(), "x", [npc(), npc("b")])

        self.assertEqual(written[-1], "world-spec")
        self.assertEqual(len(written), 3)

    def test_startup_cleanup_removes_only_unfinished_work(self):
        self.store.create_project(BOB, spec("keep"), "keep")
        self.store.create_npc(BOB, "keep", npc())
        orphan = self.leave_orphan()
        trash = orphan.with_name(".deleted-abc")
        trash.mkdir()
        stranger = self.root / "not-an-owner" / "projects" / "i-thing"
        stranger.mkdir(parents=True)

        self.assertEqual(self.store.cleanup_orphans(), 2)

        self.assertFalse(orphan.exists())
        self.assertFalse(trash.exists())
        self.assertTrue(stranger.exists())
        self.assertEqual(len(self.store.list_npcs(BOB, "keep")), 1)
        self.assertEqual(DocumentStore(backend=MemoryBackend()).cleanup_orphans(), 0)

    def test_a_damaged_project_is_not_mistaken_for_an_orphan(self):
        self.store.create_project(ALICE, spec(), "p")
        next(self.root.rglob("world-spec/r1.json")).write_text("{broken", encoding="utf-8")

        self.assertEqual(self.store.cleanup_orphans(), 0)
        self.assertEqual(len(self.files()), 1)

    def test_a_new_project_never_adopts_leftover_npcs(self):
        for create in (
            lambda: self.store.create_project(ALICE, spec(), "new"),
            lambda: self.store.restore_project(ALICE, spec(), "new", []),
        ):
            with self.subTest():
                self.leave_orphan()
                create()
                self.assertEqual(self.store.list_npcs(ALICE, PROJECT), [])
                self.store.delete_project(ALICE, PROJECT)

    def test_a_damaged_first_revision_does_not_take_the_project_down(self):
        created = self.store.create_project(ALICE, spec(), "p")
        self.store.save_world_spec(ALICE, PROJECT, spec(), "r1", "")
        next(self.root.rglob("world-spec/r1.json")).write_text("{broken", encoding="utf-8")

        project = self.store.get_project(ALICE, PROJECT)

        self.assertEqual((project.created_at, project.world_spec.revision_id), (created.created_at, "r2"))
        self.store.save_world_spec(ALICE, PROJECT, spec(), "r2", "")

    def test_records_without_the_creation_time_fall_back_to_the_first_revision(self):
        created = self.store.create_project(ALICE, spec(), "p")
        path = next(self.root.rglob("world-spec/r1.json"))
        record = json.loads(path.read_text(encoding="utf-8"))
        del record["project_created_at"]
        path.write_text(json.dumps(record), encoding="utf-8")

        self.assertEqual(self.store.get_project(ALICE, PROJECT).created_at, created.created_at)

    def test_files_in_use_make_delete_a_retryable_error(self):
        self.store.create_project(ALICE, spec(), "p")

        with patch.object(documents.os, "replace", side_effect=PermissionError("in use")):
            with self.assertRaises(documents.StorageBusyError):
                self.store.delete_project(ALICE, PROJECT)

        self.assertEqual(len(self.store.list_projects(ALICE)), 1)


class ReportCacheTests(unittest.TestCase):
    """design-v2 2.5, validation report cache. Runs on files and in memory."""

    def stores(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            for backend in (documents.FileBackend(Path(tmpdir)), MemoryBackend()):
                with self.subTest(mode=backend.mode):
                    yield DocumentStore(policy=FILE_POLICY, backend=backend)

    def counting(self):
        return patch.object(
            validation_report, "validate_npc", side_effect=validation_report.validate_npc
        )

    def read(self, store, revision_id=None):
        revision = store.get_npc(ALICE, PROJECT, "guard_kim", revision_id)
        return store.report_for(ALICE, PROJECT, revision, store.get_world_spec(ALICE, PROJECT))

    def test_a_report_is_computed_when_written_and_then_only_read(self):
        for store in self.stores():
            store.create_project(ALICE, spec(), "p")
            with self.counting() as validate:
                store.create_npc(ALICE, PROJECT, npc())
                reports = [self.read(store) for _ in range(5)]
            self.assertEqual(validate.call_count, 1)
            self.assertEqual(reports[0]["production_readiness"], "READY")
            self.assertTrue(all(item == reports[0] for item in reports))

    def test_a_new_world_spec_or_validator_version_recomputes_once(self):
        for store in self.stores():
            store.create_project(ALICE, spec(), "p")
            store.create_npc(ALICE, PROJECT, npc())
            store.save_world_spec(ALICE, PROJECT, spec(states=["Idle", "Guarded"]), "r1", "")
            with self.counting() as validate:
                changed = [self.read(store) for _ in range(3)]
            self.assertEqual(validate.call_count, 1)
            self.assertEqual(changed[0]["production_readiness"], "FAILED")
            with patch.object(validation_report, "VALIDATOR_VERSION", 999), self.counting() as validate:
                self.read(store)
                self.read(store)
            self.assertEqual(validate.call_count, 1)

    def test_losses_are_added_when_read_not_cached(self):
        for store in self.stores():
            store.create_project(ALICE, spec(), "p")
            store.create_npc(ALICE, PROJECT, npc(), import_losses=[loss()])
            key = store._npc_key(documents._owner_name(ALICE), PROJECT, "guard_kim")
            cached = json.loads(store.backend.read_report(key, 1))["report"]

            self.assertEqual((cached["production_readiness"], cached["import_losses"]), ("READY", []))
            report = self.read(store)
            self.assertEqual((report["production_readiness"], len(report["import_losses"])), ("NEEDS_REVIEW", 1))

    def test_the_cache_counts_toward_the_total_but_never_blocks_a_document(self):
        for store in self.stores():
            owner = (documents._owner_name(ALICE),)
            store.create_project(ALICE, spec(), "p")
            store.create_npc(ALICE, PROJECT, npc())
            self.assertGreater(store.backend.report_usage(owner), 0)
            documents_only = store.backend.usage(owner)
            tight = DocumentStore(policy=replace(FILE_POLICY, max_owner_bytes=documents_only * 2),
                                  backend=store.backend)

            tight.create_npc(ALICE, PROJECT, npc("second"))

            self.assertLessEqual(
                store.backend.usage(owner) + store.backend.report_usage(owner), documents_only * 2
            )
            self.assertEqual(len(tight.list_npcs(ALICE, PROJECT)), 2)

    def test_reports_go_with_their_revisions(self):
        for store in self.stores():
            owner = (documents._owner_name(ALICE),)
            pruning = DocumentStore(policy=replace(FILE_POLICY, max_revisions=2), backend=store.backend)
            pruning.create_project(ALICE, spec(), "p")
            pruning.create_npc(ALICE, PROJECT, npc())
            for number in range(1, 5):
                pruning.save_npc(ALICE, PROJECT, npc(), f"r{number}", "")
            key = pruning._npc_key(owner[0], PROJECT, "guard_kim")
            self.assertEqual(
                [number for number in range(1, 6) if store.backend.read_report(key, number)], [1, 5]
            )

            pruning.delete_project(ALICE, PROJECT)

            self.assertEqual(store.backend.report_usage(owner), 0)
            if store.mode == "memory":
                self.assertEqual(store.backend._total, 0)

    def test_a_damaged_cache_is_recomputed(self):
        for store in self.stores():
            store.create_project(ALICE, spec(), "p")
            store.create_npc(ALICE, PROJECT, npc())
            key = store._npc_key(documents._owner_name(ALICE), PROJECT, "guard_kim")
            for damaged in (b"{broken", b"[]", b'{"report": 1}', b"\xff"):
                store.backend.write_report(key, 1, damaged)
                self.assertEqual(self.read(store)["production_readiness"], "READY")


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
        documents_only = self.backend._total - self.backend.report_usage((documents._owner_name(ALICE),))
        self.backend.max_total_bytes = documents_only + 100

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
