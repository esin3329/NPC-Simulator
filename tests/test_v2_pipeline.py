"""The v2 generation pipeline and its jobs, with Gemini replaced by a script of answers.
Nothing here calls the API."""

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from google.genai import errors

import orchestrator as orchestrator_module
import pipeline_v2
from agents import generate
from agents.generate import GenerationFailed
from gemini_client import GenerationDeadlineExceeded, get_job_deadline_seconds
from npcdoc.models import NPC_ID_MAX, WorldSpec
from orchestrator import (
    GENERATION_FAILED_MESSAGE,
    QUOTA_EXCEEDED_MESSAGE,
    Orchestrator,
    job_deadline_message,
)
from pipeline_v2 import V2JobManager, run_generate_npc_pipeline
from storage.documents import (
    AlreadyExistsError,
    DocumentStore,
    InvalidRequestError,
    MemoryBackend,
    OwnerQuotaError,
    QuotaExceededError,
    StorageBusyError,
    StorageFullError,
)
from tests.v2_fixtures import node, option, world_spec_data

OWNER = "owner-1"
OTHER = "owner-2"
SECRET = "SECRET-client-key-9876"


def answer(system_name="archive_keeper", count=3) -> dict:
    """What the model writes: a chain of `count` nodes and one ambient line."""
    nodes = [
        node(f"n{index}", [option(f"o{index}", f"n{index + 1}")] if index < count - 1 else [], is_end=index == count - 1)
        for index in range(count)
    ]
    return {
        "profile": {
            "system_name": system_name,
            "display_name": "기록 관리인",
            "personality_tags": ["신중함"],
            "faction": "authority",
        },
        "root_node": "n0",
        "nodes": nodes,
        "ambient_lines": [{"id": "murmur", "text": "서류가 바스락거린다."}],
    }


def broken(system_name="archive_keeper") -> dict:
    data = answer(system_name)
    data["nodes"][1]["options"][0]["next_node_id"] = "ghost"
    return data


class Script:
    """Stands in for generate_text: the next answer each call, and the keys it was given."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.prompts = []
        self.api_keys = []

    def __call__(self, contents, config, api_key=None):
        self.prompts.append(contents)
        self.api_keys.append(api_key)
        item = self.answers.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)


def api_error(code: int) -> errors.APIError:
    return errors.APIError(code, {"error": {"code": code, "message": "details", "status": "X"}})


def new_store(directory: str | None = None) -> DocumentStore:
    return DocumentStore(Path(directory)) if directory else DocumentStore(backend=MemoryBackend())


def new_project(store: DocumentStore, owner: str = OWNER) -> str:
    project = store.create_project(owner, WorldSpec.model_validate(world_spec_data()), "town")
    return project.project_id


def run(store, pid, script, **options):
    with patch.object(generate, "generate_text", script):
        return run_generate_npc_pipeline(store, OWNER, pid, "기록 보관소 관리인", **options)


class PipelineTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        self.store = new_store(self.directory)
        self.pid = new_project(self.store)

    def test_a_valid_answer_is_stored_as_the_first_revision_after_one_call(self):
        stages = []
        script = Script(answer())

        result = run(self.store, self.pid, script, progress_callback=stages.append)

        self.assertEqual(stages, ["generating", "validating", "saving", "completed"])
        self.assertEqual(len(script.prompts), 1)
        self.assertEqual(set(result), {"project_id", "npc_id", "revision_id", "validation", "metrics"})
        self.assertEqual((result["project_id"], result["npc_id"], result["revision_id"]), (self.pid, "archive_keeper", "r1"))
        self.assertEqual(result["validation"]["production_readiness"], "READY")
        self.assertEqual(result["metrics"]["model_calls"], 1)
        stored = self.store.get_npc(OWNER, self.pid, "archive_keeper")
        self.assertEqual((stored.revision_id, stored.reason), ("r1", "generated"))
        self.assertEqual(stored.validation["production_readiness"], "READY")
        self.assertTrue(all(item.loc_key for item in stored.document.nodes))

    def test_a_critical_problem_is_retried_and_the_average_stays_within_two_calls(self):
        scripts = [Script(answer("a_one")), Script(broken("a_two"), answer("a_two")), Script(answer("a_three")), Script(answer("a_four"))]

        results = [run(self.store, self.pid, script) for script in scripts]

        calls = [len(script.prompts) for script in scripts]
        self.assertEqual(calls, [1, 2, 1, 1])
        self.assertLessEqual(sum(calls) / len(calls), 2)
        self.assertEqual([item["metrics"]["retries"] for item in results], [0, 1, 0, 0])
        self.assertIn("broken_link", scripts[1].prompts[1])
        self.assertEqual(len(self.store.list_npcs(OWNER, self.pid)), 4)

    def test_when_every_attempt_is_critical_nothing_is_stored(self):
        script = Script(broken(), broken(), broken())

        with self.assertRaises(GenerationFailed) as raised:
            run(self.store, self.pid, script)

        self.assertEqual(raised.exception.model_calls, 3)
        self.assertEqual(self.store.list_npcs(OWNER, self.pid), [])

    def test_a_taken_generated_id_gets_a_number_and_the_loc_keys_follow_it(self):
        scripts = [Script(answer()) for _ in range(3)]
        results = [run(self.store, self.pid, script) for script in scripts]

        self.assertEqual([item["npc_id"] for item in results], ["archive_keeper", "archive_keeper_2", "archive_keeper_3"])
        for result in results[1:]:
            document = self.store.get_npc(OWNER, self.pid, result["npc_id"]).document
            keys = [node.loc_key for node in document.nodes]
            keys += [option.loc_key for node in document.nodes for option in node.options]
            keys += [line.loc_key for line in document.ambient_lines]
            self.assertTrue(all(key.startswith((f"npc.{result['npc_id']}.", f"bark.{result['npc_id']}.")) for key in keys), keys)
            self.assertEqual(len(keys), len(set(keys)))
            self.assertEqual(result["validation"]["production_readiness"], "READY")
            self.assertNotIn("duplicate_loc_key", [item["code"] for item in result["validation"]["issue_details"]])
        self.assertEqual(self.store.get_npc(OWNER, self.pid, "archive_keeper").document.nodes[0].loc_key, "npc.archive_keeper.n0")

    def test_a_twin_that_differs_only_in_letter_case_counts_as_taken(self):
        run(self.store, self.pid, Script(answer("Archive_Keeper")))

        result = run(self.store, self.pid, Script(answer("archive_keeper")))

        self.assertEqual(result["npc_id"], "archive_keeper_2")

    def test_a_long_taken_id_stays_within_the_limit_and_apart(self):
        name = "k" * NPC_ID_MAX
        first = run(self.store, self.pid, Script(answer(name)))
        second = run(self.store, self.pid, Script(answer(name)))
        third = run(self.store, self.pid, Script(answer(name)))

        ids = [first["npc_id"], second["npc_id"], third["npc_id"]]
        self.assertEqual(ids[0], name)
        self.assertEqual(len(set(ids)), 3)
        self.assertTrue(all(len(item) <= NPC_ID_MAX for item in ids))

    def test_an_explicit_id_is_kept_and_a_taken_one_is_refused(self):
        result = run(self.store, self.pid, Script(answer()), npc_id="guard_x")
        self.assertEqual(result["npc_id"], "guard_x")
        self.assertEqual(self.store.get_npc(OWNER, self.pid, "guard_x").document.nodes[0].loc_key, "npc.guard_x.n0")

        with self.assertRaises(AlreadyExistsError):
            run(self.store, self.pid, Script(answer()), npc_id="guard_x")
        with self.assertRaises(InvalidRequestError):
            run(self.store, self.pid, Script(answer()), npc_id="GUARD_X")
        self.assertEqual(len(self.store.list_npcs(OWNER, self.pid)), 1)

    def test_a_windows_reserved_model_name_is_not_used_as_it_is(self):
        result = run(self.store, self.pid, Script(answer("con")))

        self.assertEqual(result["npc_id"], "con_npc")

    def test_another_owners_project_is_not_found_and_the_model_is_not_called(self):
        script = Script(answer())
        from storage.documents import NotFoundError

        with self.assertRaises(NotFoundError):
            with patch.object(generate, "generate_text", script):
                run_generate_npc_pipeline(self.store, OTHER, self.pid, "x")
        self.assertEqual(script.prompts, [])

    def test_the_depth_limit_reaches_the_model_and_the_report(self):
        script = Script(answer(count=4), answer(count=4))
        with self.assertRaises(GenerationFailed):
            run(self.store, self.pid, Script(answer(count=4), answer(count=4), answer(count=4)), max_dialogue_depth=3)

        result = run(self.store, self.pid, script, max_dialogue_depth=4)

        self.assertEqual(len(script.prompts), 1)
        self.assertIn("at most 4 nodes on any path", script.prompts[0])
        self.assertEqual(result["validation"]["production_readiness"], "READY")

    def test_the_pipeline_never_runs_a_v1_agent(self):
        forbidden = AssertionError("a v1 agent was called")
        names = ("run_design_agent", "run_developer_agent", "run_qa_agent", "run_self_healing_agent", "run_bulk_generator")
        patches = [patch.object(orchestrator_module, name, side_effect=forbidden) for name in names]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        for name in ("developer_agent", "qa_agent", "bulk_generator", "run_self_healing_agent"):
            self.assertFalse(hasattr(pipeline_v2, name))

        self.assertEqual(run(self.store, self.pid, Script(broken(), answer()))["metrics"]["model_calls"], 2)


def wait_done(manager, job_id, owner=OWNER, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        job = manager.get(job_id, owner)
        if job is not None and job["status"] in ("COMPLETED", "FAILED"):
            # The slot is given back right after the last state is set.
            while manager.orchestrator._active_generations and time.monotonic() < end:
                time.sleep(0.005)
            return job
        time.sleep(0.005)
    raise AssertionError(f"job {job_id} did not finish: {manager.get(job_id, owner)}")


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class JobTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "store"
        self.store = new_store(str(self.root))
        self.pid = new_project(self.store)
        self.orchestrator = Orchestrator(output_dir=Path(directory.name) / "v1")
        self.orchestrator.persist_job_state = True
        self.clock = Clock()
        self.manager = self.make_manager()

    def make_manager(self, store=None, getter=None):
        manager = V2JobManager(self.orchestrator, getter or (lambda: store or self.store), clock=self.clock)
        # Registered after the directory's cleanup, so it runs first: no job may still be
        # writing under the directory when it is removed.
        self.addCleanup(manager.shutdown, wait=True)
        return manager

    def submit(self, script_or_error, manager=None, **options):
        manager = manager or self.manager
        job = None
        if isinstance(script_or_error, BaseException):
            with patch.object(pipeline_v2, "generate_npc", side_effect=script_or_error):
                job = manager.submit(OWNER, self.pid, "concept", **options)
                return wait_done(manager, job["job_id"])
        with patch.object(generate, "generate_text", script_or_error):
            job = manager.submit(OWNER, self.pid, "concept", **options)
            return wait_done(manager, job["job_id"])

    def job_files(self):
        return sorted((self.root / ".jobs").glob("*.json"))

    def test_a_job_runs_through_to_a_stored_npc(self):
        script = Script(answer())

        job = self.submit(script, api_key=SECRET)

        self.assertEqual((job["status"], job["stage"], job["error"], job["error_code"]), ("COMPLETED", "completed", None, None))
        self.assertEqual(job["result_ref"], {"project_id": self.pid, "npc_id": "archive_keeper", "revision_id": "r1"})
        self.assertEqual(job["validation_summary"]["production_readiness"], "READY")
        self.assertEqual(job["validation_summary"]["issues_by_severity"], {"critical": 0, "major": 0, "minor": 0})
        self.assertEqual(job["metrics"]["model_calls"], 1)
        self.assertEqual(script.api_keys, [SECRET])
        self.assertEqual(set(job), {
            "job_id", "status", "stage", "project_id", "result_ref", "validation_summary", "metrics",
            "error", "error_code", "message", "created_at", "updated_at",
        })
        self.assertEqual(self.store.get_npc(OWNER, self.pid, "archive_keeper").revision_id, "r1")
        self.assertEqual(self.orchestrator._active_generations, 0)

    def test_a_job_is_visible_to_its_owner_only(self):
        job = self.submit(Script(answer()))

        self.assertIsNotNone(self.manager.get(job["job_id"], OWNER))
        self.assertIsNone(self.manager.get(job["job_id"], OTHER))
        self.assertIsNone(self.manager.get("0" * 32, OWNER))

    def test_the_stages_are_reported_while_the_job_runs(self):
        reached, release = threading.Event(), threading.Event()

        def slow(*args, **kwargs):
            reached.set()
            self.assertTrue(release.wait(5))
            return answer_generation()

        def answer_generation():
            with patch.object(generate, "generate_text", Script(answer())):
                return generate.generate_npc(WorldSpec.model_validate(world_spec_data()), "x")

        with patch.object(pipeline_v2, "generate_npc", slow):
            job = self.manager.submit(OWNER, self.pid, "concept")
            self.assertEqual(job["status"], "QUEUED")
            self.assertTrue(reached.wait(5))
            running = self.manager.get(job["job_id"], OWNER)
            self.assertEqual((running["status"], running["stage"]), ("RUNNING", "generating"))
            release.set()
            done = wait_done(self.manager, job["job_id"])

        self.assertEqual(done["status"], "COMPLETED")

    def test_exhausted_retries_fail_with_the_fixed_message_and_free_the_slot(self):
        with self.assertLogs("npc_simulator", "ERROR"):
            job = self.submit(Script(broken(), broken(), broken()))

        self.assertEqual((job["status"], job["stage"], job["error_code"]), ("FAILED", "failed", "generation_failed"))
        self.assertEqual((job["error"], job["message"]), (GENERATION_FAILED_MESSAGE, GENERATION_FAILED_MESSAGE))
        self.assertNotIn("ghost", json.dumps(job))
        self.assertIsNone(job["result_ref"])
        self.assertEqual(self.orchestrator._active_generations, 0)
        self.assertEqual(self.store.list_npcs(OWNER, self.pid), [])

    def test_the_job_deadline_fails_the_job_with_a_timeout(self):
        with self.assertLogs("npc_simulator", "ERROR"):
            job = self.submit(GenerationDeadlineExceeded("no time"))

        self.assertEqual((job["status"], job["stage"], job["error_code"]), ("FAILED", "failed", "timeout"))
        expected = job_deadline_message(get_job_deadline_seconds())
        self.assertEqual((job["error"], job["message"]), (expected, expected))
        self.assertEqual(self.orchestrator._active_generations, 0)

    def test_the_run_is_given_the_job_deadline(self):
        seen = []

        def look(*args, **kwargs):
            from gemini_client import remaining_seconds

            seen.append(remaining_seconds())
            raise GenerationDeadlineExceeded("stop")

        with self.assertLogs("npc_simulator", "ERROR"), patch.object(pipeline_v2, "generate_npc", look):
            job = self.manager.submit(OWNER, self.pid, "concept")
            wait_done(self.manager, job["job_id"])

        self.assertTrue(0 < seen[0] <= get_job_deadline_seconds())

    def test_gemini_and_storage_errors_map_to_codes_with_safe_messages(self):
        self.orchestrator.max_generations_per_hour = 100
        rejected = lambda code: (api_error(code), "api_rejected", f"Gemini API rejected the request (HTTP {code}). Check the API key or request settings.")
        cases = [
            (api_error(429), "quota_exceeded", QUOTA_EXCEEDED_MESSAGE),
            rejected(403),
            rejected(400),
            rejected(401),
            (api_error(500), "internal_error", GENERATION_FAILED_MESSAGE),
            (AlreadyExistsError("NPC 'x' already exists"), "conflict", pipeline_v2.ALREADY_EXISTS_MESSAGE),
            (OwnerQuotaError("quota text"), "storage_error", "quota text"),
            (QuotaExceededError("too many"), "storage_error", "too many"),
            (StorageBusyError("busy"), "storage_error", "busy"),
            (StorageFullError("full"), "storage_error", "full"),
            (InvalidRequestError("bad"), "storage_error", "bad"),
            (pipeline_v2.NotFoundError("not found"), "storage_error", pipeline_v2.NOT_FOUND_MESSAGE),
            (RuntimeError(f"boom {SECRET} /srv/path"), "internal_error", GENERATION_FAILED_MESSAGE),
        ]
        for error, code, message in cases:
            with self.subTest(error=repr(error)), self.assertLogs("npc_simulator", "ERROR") as logs:
                job = self.submit(error, api_key=SECRET)

                self.assertEqual((job["status"], job["error_code"], job["error"], job["message"]), ("FAILED", code, message, message))
                self.assertNotIn(SECRET, "\n".join(logs.output))
                self.assertNotIn(SECRET, json.dumps(job))
                self.assertEqual(self.orchestrator._active_generations, 0)

    def test_the_client_key_is_in_no_log_response_or_job_file(self):
        with self.assertLogs("npc_simulator", "ERROR") as logs:
            failed = self.submit(RuntimeError(f"upstream said {SECRET}"), api_key=SECRET)
        completed = self.submit(Script(answer()), api_key=SECRET)

        self.assertNotIn(SECRET, "\n".join(logs.output))
        self.assertIn("[REDACTED]", "\n".join(logs.output))
        files = self.job_files()
        self.assertEqual(len(files), 2)
        for job in (failed, completed):
            self.assertNotIn(SECRET, json.dumps(job))
        for path in files:
            self.assertNotIn(SECRET, path.read_text(encoding="utf-8"))
            self.assertNotIn("api_key", path.read_text(encoding="utf-8"))

    def test_v1_and_v2_share_the_generation_limits(self):
        self.orchestrator.max_active_generations = 1
        release = threading.Event()

        def blocked(*args, **kwargs):
            self.assertTrue(release.wait(5))
            raise GenerationDeadlineExceeded("done")

        with self.assertLogs("npc_simulator", "ERROR"), patch.object(pipeline_v2, "generate_npc", blocked):
            first = self.manager.submit(OWNER, self.pid, "concept")
            refused = self.manager.submit(OTHER, self.pid, "concept")
            self.assertEqual((refused["status"], refused["reason"], refused["retry_after"]), ("REJECTED", "capacity", 2))
            # The v1 routes see the same slot.
            self.assertEqual(self.orchestrator.try_acquire_generation("someone")["reason"], "capacity")
            release.set()
            wait_done(self.manager, first["job_id"])

        self.assertIsNone(self.orchestrator.try_acquire_generation("someone"))
        self.orchestrator.release_generation_slot()

    def test_the_hourly_limit_is_shared_with_v1_and_counted_per_session(self):
        self.orchestrator.max_generations_per_hour = 1
        self.assertIsNone(self.orchestrator.try_acquire_generation(OWNER))  # a v1 generation
        self.orchestrator.release_generation_slot()

        refused = self.manager.submit(OWNER, self.pid, "concept")

        self.assertEqual((refused["status"], refused["reason"]), ("REJECTED", "rate_limit"))
        self.assertGreaterEqual(refused["retry_after"], 1)
        self.assertEqual(self.orchestrator._active_generations, 0)
        with patch.object(generate, "generate_text", Script(answer())):
            allowed = self.manager.submit(OTHER, new_project(self.store, OTHER), "concept")
            self.assertEqual(allowed["status"], "QUEUED")
            wait_done(self.manager, allowed["job_id"], OTHER)

    def test_job_files_live_under_the_store_root_and_the_store_ignores_them(self):
        job = self.submit(Script(answer()))

        path = self.root / ".jobs" / f"{job['job_id']}.json"
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "COMPLETED")
        self.assertEqual(saved["result_ref"]["revision_id"], "r1")
        self.assertFalse(list((self.root / ".jobs").glob("*.tmp")))
        self.assertEqual(self.store.cleanup_orphans(), 0)
        self.assertTrue(path.exists())
        self.assertEqual([item.project_id for item in self.store.list_projects(OWNER)], [self.pid])
        self.assertEqual([item.document.npc_id for item in self.store.list_npcs(OWNER, self.pid)], ["archive_keeper"])

    def test_nothing_is_written_for_a_memory_store_or_with_persistence_off(self):
        memory = new_store()
        memory_pid = new_project(memory)
        manager = self.make_manager(memory)
        with patch.object(generate, "generate_text", Script(answer())):
            job = manager.submit(OWNER, memory_pid, "concept")
            self.assertEqual(wait_done(manager, job["job_id"])["status"], "COMPLETED")
        self.assertEqual(memory.get_npc(OWNER, memory_pid, "archive_keeper").revision_id, "r1")

        self.orchestrator.persist_job_state = False
        self.submit(Script(answer("second_one")))

        self.assertFalse((self.root / ".jobs").exists())

    def test_the_current_store_is_looked_up_for_every_job(self):
        other_store = new_store()
        other_pid = new_project(other_store)
        current = [self.store]
        manager = self.make_manager(getter=lambda: current[0])

        current[0] = other_store
        with patch.object(generate, "generate_text", Script(answer())):
            job = manager.submit(OWNER, other_pid, "concept")
            self.assertEqual(wait_done(manager, job["job_id"])["status"], "COMPLETED")

        self.assertEqual(len(other_store.list_npcs(OWNER, other_pid)), 1)
        self.assertEqual(self.store.list_npcs(OWNER, self.pid), [])

    def write_job_file(self, job_id, **fields):
        state = {
            "job_id": job_id,
            "status": "RUNNING",
            "stage": "generating",
            "project_id": self.pid,
            "result_ref": None,
            "validation_summary": None,
            "metrics": None,
            "error": None,
            "error_code": None,
            "message": "Generating the NPC.",
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
            "finished_at": None,
            "_owner_id": OWNER,
            **fields,
        }
        directory = self.root / ".jobs"
        directory.mkdir(exist_ok=True)
        (directory / f"{job_id}.json").write_text(json.dumps(state), encoding="utf-8")

    def test_a_restart_fails_unfinished_jobs_and_keeps_finished_ones_with_their_npc(self):
        done = self.submit(Script(answer()))
        gone = self.submit(Script(answer("second_one")))
        self.store.delete_npc(OWNER, self.pid, "second_one")
        for status, job_id in (("QUEUED", "a" * 32), ("RUNNING", "b" * 32)):
            self.write_job_file(job_id, status=status, stage="queued" if status == "QUEUED" else "generating")
        (self.root / ".jobs" / "not-a-job.json").write_text("{broken", encoding="utf-8")
        self.write_job_file("c" * 32, status="UNKNOWN")
        (self.root / ".jobs" / ("d" * 32 + ".json")).write_text(json.dumps({"job_id": "e" * 32}), encoding="utf-8")

        restarted = self.make_manager()

        kept = restarted.get(done["job_id"], OWNER)
        self.assertEqual((kept["status"], kept["result_ref"]), ("COMPLETED", done["result_ref"]))
        self.assertEqual(kept["validation_summary"], done["validation_summary"])
        lost = restarted.get(gone["job_id"], OWNER)
        self.assertEqual((lost["status"], lost["stage"], lost["error_code"]), ("FAILED", "failed", "result_missing"))
        self.assertIsNone(lost["result_ref"])
        for job_id in ("a" * 32, "b" * 32):
            interrupted = restarted.get(job_id, OWNER)
            self.assertEqual((interrupted["status"], interrupted["stage"], interrupted["error_code"]), ("FAILED", "failed", "interrupted"))
            self.assertEqual(interrupted["error"], pipeline_v2.INTERRUPTED_MESSAGE)
        for ignored in ("c" * 32, "d" * 32, "e" * 32):
            self.assertIsNone(restarted.get(ignored, OWNER))
        # A job still belongs to its session after the restart.
        self.assertIsNone(restarted.get(done["job_id"], OTHER))
        # What was recovered is written back, so that a second restart sees the same.
        again = self.make_manager().get("b" * 32, OWNER)
        self.assertEqual(again["status"], "FAILED")
        self.assertEqual(self.orchestrator._active_generations, 0)

    def test_a_completed_job_is_kept_only_while_its_exact_revision_exists(self):
        done = self.submit(Script(answer()))
        self.write_job_file(
            "f" * 32,
            status="COMPLETED",
            stage="completed",
            result_ref={"project_id": self.pid, "npc_id": "archive_keeper", "revision_id": "r9"},
        )
        self.write_job_file("9" * 32, status="COMPLETED", stage="completed", result_ref=None)

        restarted = self.make_manager()

        self.assertEqual(restarted.get(done["job_id"], OWNER)["status"], "COMPLETED")
        for job_id in ("f" * 32, "9" * 32):
            self.assertEqual(restarted.get(job_id, OWNER)["error_code"], "result_missing")

    def test_finished_jobs_are_forgotten_after_the_retention_time_and_beyond_the_maximum(self):
        self.orchestrator.job_retention_seconds = 100
        self.orchestrator.max_retained_jobs = 2
        first = self.submit(Script(answer("one")))
        self.clock.now += 1
        second = self.submit(Script(answer("two")))
        self.clock.now += 1
        third = self.submit(Script(answer("three")))

        # The oldest finished job went when the maximum was exceeded, with its file.
        self.assertIsNone(self.manager.get(first["job_id"], OWNER))
        self.assertFalse((self.root / ".jobs" / f"{first['job_id']}.json").exists())
        self.assertIsNotNone(self.manager.get(second["job_id"], OWNER))
        self.assertEqual(len(self.job_files()), 2)

        self.clock.now += 99  # second finished 100 seconds ago, third 99
        self.assertIsNone(self.manager.get(second["job_id"], OWNER))
        self.assertIsNotNone(self.manager.get(third["job_id"], OWNER))
        self.clock.now += 1
        self.assertIsNone(self.manager.get(third["job_id"], OWNER))
        self.assertEqual(self.job_files(), [])

    def job_state(self, job_id):
        return json.loads((self.root / ".jobs" / f"{job_id}.json").read_text(encoding="utf-8"))

    def test_a_restart_keeps_what_an_already_failed_job_recorded(self):
        self.orchestrator.max_generations_per_hour = 100
        with self.assertLogs("npc_simulator", "ERROR"):
            timed_out = self.submit(GenerationDeadlineExceeded("late"))
            limited = self.submit(api_error(429))
        self.write_job_file("a" * 32, status="RUNNING")
        before = {job["job_id"]: self.job_state(job["job_id"]) for job in (timed_out, limited)}

        first = self.make_manager()
        interrupted = self.job_state("a" * 32)
        second = self.make_manager()

        self.assertEqual(interrupted["error_code"], "interrupted")
        self.assertEqual(self.job_state("a" * 32), interrupted)  # a second restart changes nothing
        for manager in (first, second):
            for job_id, saved in before.items():
                kept = manager.get(job_id, OWNER)
                self.assertEqual(
                    (kept["status"], kept["stage"], kept["error_code"], kept["error"], kept["message"]),
                    ("FAILED", "failed", saved["error_code"], saved["error"], saved["message"]),
                )
                self.assertEqual(self.job_state(job_id)["finished_at"], saved["finished_at"])
            self.assertEqual(manager.get("a" * 32, OWNER)["error_code"], "interrupted")
        self.assertEqual({before[job["job_id"]]["error_code"] for job in (timed_out, limited)}, {"timeout", "quota_exceeded"})

    def test_a_damaged_result_reference_never_counts_as_a_stored_result(self):
        done = self.submit(Script(answer()))
        good = done["result_ref"]
        damaged = {
            "no revision": {**good, "revision_id": None},
            "empty revision": {**good, "revision_id": ""},
            "number revision": {**good, "revision_id": 1},
            "no npc": {**good, "npc_id": None},
            "missing key": {key: good[key] for key in ("project_id", "npc_id")},
            "list": [good],
            "string": "r1",
        }
        for position, (name, reference) in enumerate(damaged.items()):
            self.write_job_file(f"{position:032x}", status="COMPLETED", stage="completed", result_ref=reference)

        restarted = self.make_manager()

        for position, name in enumerate(damaged):
            with self.subTest(name):
                job = restarted.get(f"{position:032x}", OWNER)
                self.assertEqual((job["status"], job["error_code"], job["result_ref"]), ("FAILED", "result_missing", None))
        self.assertEqual(restarted.get(done["job_id"], OWNER)["status"], "COMPLETED")

    def test_a_failure_before_the_worker_starts_gives_the_slot_back(self):
        broken = [False]

        def getter():
            if broken[0]:
                raise OSError("disk gone")
            return self.store

        manager = self.make_manager(getter=getter)
        broken[0] = True
        with self.assertRaises(OSError):
            manager.submit(OWNER, self.pid, "concept")

        self.assertEqual(self.orchestrator._active_generations, 0)
        self.assertEqual((manager._jobs, manager._threads), ({}, {}))
        self.assertEqual(self.job_files(), [])
        broken[0] = False
        with patch.object(generate, "generate_text", Script(answer())):
            job = manager.submit(OWNER, self.pid, "concept")
            self.assertEqual(wait_done(manager, job["job_id"])["status"], "COMPLETED")

    def test_a_failure_while_the_worker_starts_up_still_gives_the_slot_back(self):
        with self.assertLogs("npc_simulator", "ERROR"), patch.object(
            pipeline_v2, "get_job_deadline_seconds", side_effect=RuntimeError("bad setting")
        ):
            job = self.manager.submit(OWNER, self.pid, "concept")
            done = wait_done(self.manager, job["job_id"])

        self.assertEqual((done["status"], done["error_code"]), ("FAILED", "internal_error"))
        self.assertEqual(self.orchestrator._active_generations, 0)

    def test_a_shutdown_between_the_slot_and_the_registration_is_noticed_and_frees_the_slot(self):
        real = self.orchestrator.try_acquire_generation

        def acquire_then_shut_down(owner_id):
            rejection = real(owner_id)
            self.manager.shutdown(wait=False)
            return rejection

        with patch.object(self.orchestrator, "try_acquire_generation", acquire_then_shut_down):
            with self.assertRaises(RuntimeError):
                self.manager.submit(OWNER, self.pid, "concept")

        self.assertEqual(self.orchestrator._active_generations, 0)
        self.assertEqual((self.manager._jobs, self.manager._threads), ({}, {}))
        self.assertEqual(self.job_files(), [])

    def test_every_job_accepted_while_shutting_down_has_ended_when_shutdown_returns(self):
        self.orchestrator.max_active_generations = 50
        self.orchestrator.max_generations_per_hour = 500
        outcome = {
            "project_id": self.pid,
            "npc_id": "n",
            "revision_id": "r1",
            "validation": {
                "production_readiness": "READY", "overall_score": 100, "issue_count": 0,
                "issues_by_severity": {"critical": [], "major": [], "minor": []},
            },
            "metrics": {},
        }
        submitters, gate = 8, threading.Barrier(9)
        accepted, refused = [], []

        def submit():
            gate.wait(5)
            try:
                accepted.append(self.manager.submit(OWNER, self.pid, "concept")["job_id"])
            except RuntimeError:
                refused.append(1)

        with patch.object(pipeline_v2, "run_generate_npc_pipeline", return_value=outcome):
            threads = [threading.Thread(target=submit) for _ in range(submitters)]
            for thread in threads:
                thread.start()
            gate.wait(5)
            self.manager.shutdown(wait=True)
            # Nothing may still be running, and nothing may start later.
            ended = [self.manager.get(job_id, OWNER)["status"] for job_id in accepted]
            active = self.orchestrator._active_generations
            for thread in threads:
                thread.join(5)

        self.assertEqual(len(accepted) + len(refused), submitters)
        self.assertEqual(active, 0)
        self.assertEqual(ended, ["COMPLETED"] * len(ended))
        self.assertEqual([self.manager.get(job_id, OWNER)["status"] for job_id in accepted], ["COMPLETED"] * len(accepted))
        self.assertEqual(self.orchestrator._active_generations, 0)

    def test_two_jobs_that_generate_the_same_name_at_once_both_complete_under_different_ids(self):
        for names in (("archive_keeper", "archive_keeper"), ("Archive_Keeper", "archive_keeper")):
            with self.subTest(names=names):
                store = new_store()
                pid = new_project(store)
                manager = self.make_manager(store)
                original, lock = store.list_npcs, threading.Lock()
                looked_up, barrier = [0], threading.Barrier(2)

                def list_npcs(*args, **kwargs):
                    # Both jobs see the project before either has saved, as in a real race.
                    result = original(*args, **kwargs)
                    with lock:
                        looked_up[0] += 1
                        first_round = looked_up[0] <= 2
                    if first_round:
                        barrier.wait(5)
                    return result

                with patch.object(generate, "generate_text", Script(*(answer(name) for name in names))), patch.object(
                    store, "list_npcs", list_npcs
                ):
                    jobs = [manager.submit(OWNER, pid, "concept") for _ in names]
                    done = [wait_done(manager, job["job_id"]) for job in jobs]

                self.assertEqual([job["status"] for job in done], ["COMPLETED", "COMPLETED"], done)
                ids = [job["result_ref"]["npc_id"] for job in done]
                self.assertEqual({item.lower() for item in ids}, {"archive_keeper", "archive_keeper_2"})
                for npc_id in ids:
                    document = store.get_npc(OWNER, pid, npc_id).document
                    keys = [node.loc_key for node in document.nodes]
                    keys += [option.loc_key for node in document.nodes for option in node.options]
                    keys += [line.loc_key for line in document.ambient_lines]
                    self.assertTrue(all(key.startswith((f"npc.{npc_id}.", f"bark.{npc_id}.")) for key in keys), keys)
                    self.assertEqual(len(keys), len(set(keys)))
                self.assertEqual(len(store.list_npcs(OWNER, pid)), 2)

    def test_shutdown_waits_for_running_jobs_and_refuses_new_ones(self):
        started, release = threading.Event(), threading.Event()

        def blocked(*args, **kwargs):
            started.set()
            self.assertTrue(release.wait(5))
            raise GenerationDeadlineExceeded("done")

        with self.assertLogs("npc_simulator", "ERROR"), patch.object(pipeline_v2, "generate_npc", blocked):
            job = self.manager.submit(OWNER, self.pid, "concept")
            self.assertTrue(started.wait(5))
            closer = threading.Thread(target=self.manager.shutdown, kwargs={"wait": True})
            closer.start()
            closer.join(0.2)
            self.assertTrue(closer.is_alive())  # the job still runs
            release.set()
            closer.join(5)

        self.assertFalse(closer.is_alive())
        self.assertEqual(self.manager.get(job["job_id"], OWNER)["status"], "FAILED")
        self.assertEqual(self.orchestrator._active_generations, 0)
        with self.assertRaises(RuntimeError):
            self.manager.submit(OWNER, self.pid, "concept")
        self.assertEqual(self.orchestrator._active_generations, 0)

    def test_a_job_that_is_still_running_is_never_purged(self):
        self.orchestrator.job_retention_seconds = 100
        self.orchestrator.max_retained_jobs = 1
        started, release = threading.Event(), threading.Event()

        def blocked(*args, **kwargs):
            started.set()
            self.assertTrue(release.wait(5))
            raise GenerationDeadlineExceeded("done")

        with self.assertLogs("npc_simulator", "ERROR"), patch.object(pipeline_v2, "generate_npc", blocked):
            job = self.manager.submit(OWNER, self.pid, "concept")
            self.assertTrue(started.wait(5))
            self.clock.now += 10_000
            self.assertEqual(self.manager.get(job["job_id"], OWNER)["status"], "RUNNING")
            release.set()
            wait_done(self.manager, job["job_id"])


if __name__ == "__main__":
    unittest.main()
