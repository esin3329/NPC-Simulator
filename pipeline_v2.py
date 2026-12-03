"""v2 generation pipeline and its asynchronous jobs (design-v2.md T6).

One model-written NPC goes straight into a project: WorldSpec -> agents.generate (which
retries critical findings itself) -> final validation report -> DocumentStore. Nothing from v1
runs here: no design, developer, QA, self-healing or bulk agent.

Jobs share the generation slots of the v1 routes (`Orchestrator.try_acquire_generation`), so
MAX_ACTIVE_JOBS and MAX_GENERATIONS_PER_HOUR bound v1 and v2 together. The user's API key is only
ever an argument of the worker thread: it is not part of a job, a response, a log line (errors
are logged with `log_generation_failure`) or a job file.
"""

import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from google.genai import errors as genai_errors

from agents.generate import GenerationFailed, generate_npc
from gemini_client import GenerationDeadlineExceeded, deadline, get_job_deadline_seconds
from npcdoc.ids import assign_loc_keys, is_windows_reserved, shorten_id
from npcdoc.models import NPC_ID_MAX, NpcDocument
from orchestrator import (
    GENERATION_FAILED_MESSAGE,
    job_deadline_message,
    log_generation_failure,
    public_error_message,
)
from storage.documents import (
    AlreadyExistsError,
    DocumentStore,
    DocumentTooLargeError,
    InvalidRequestError,
    NotFoundError,
    QuotaExceededError,
    StorageBusyError,
    StorageError,
    StorageFullError,
)
from validation import validate_npc


logger = logging.getLogger("npc_simulator")

DEFAULT_MAX_DIALOGUE_DEPTH = 3
JOB_ID_PATTERN = re.compile(r"[0-9a-f]{32}")
JOB_STATUSES = ("QUEUED", "RUNNING", "COMPLETED", "FAILED")
_FINISHED = ("COMPLETED", "FAILED")
# Under the store's root. DocumentStore only reads 32-character hex folders there, so this
# folder (and anything else starting with a dot) is invisible to it.
JOB_DIRECTORY = ".jobs"
# How often a generated id is looked up and saved again when another job took it first.
_ID_ROUNDS = 10

ALREADY_EXISTS_MESSAGE = "An NPC with this id already exists in the project. Use another npc_id."
NOT_FOUND_MESSAGE = "The project no longer exists."
INTERRUPTED_MESSAGE = "The worker stopped before this job completed. Start a new generation."
RESULT_MISSING_MESSAGE = "The generated NPC is no longer stored. Start a new generation."
COMPLETED_MESSAGE = "NPC generated and saved."
_STAGE_MESSAGES = {
    "queued": "Waiting to start.",
    "generating": "Generating the NPC.",
    "validating": "Validating the NPC.",
    "saving": "Saving the NPC.",
}
_STORAGE_ERRORS = (
    NotFoundError,
    QuotaExceededError,
    DocumentTooLargeError,  # also OwnerQuotaError
    StorageBusyError,
    StorageFullError,
    InvalidRequestError,
)
_MAX_MESSAGE_CHARS = 300

ProgressCallback = Callable[[str], None]


# --- The pipeline ----------------------------------------------------------------------


def _free_npc_id(base: str, taken: set[str]) -> str:
    """`base`, or base_2, base_3, ... when a project already has an NPC with that name in
    any letter case (Windows and macOS treat those as one file)."""
    if base.lower() not in taken:
        return base
    number = 2
    while True:
        candidate = shorten_id(f"{base}_{number}", NPC_ID_MAX)
        if candidate.lower() not in taken and not is_windows_reserved(candidate):
            return candidate
        number += 1


def _with_npc_id(document: NpcDocument, npc_id: str) -> NpcDocument:
    """A copy under another id, with every loc key derived again. assign_loc_keys never
    replaces a key, so the old ones are cleared first."""
    result = document.model_copy(deep=True)
    result.npc_id = npc_id
    for node in result.nodes:
        node.loc_key = None
        for option in node.options:
            option.loc_key = None
    for line in result.ambient_lines:
        line.loc_key = None
    return assign_loc_keys(result)


def run_generate_npc_pipeline(
    store: DocumentStore,
    owner_id: str,
    project_id: str,
    concept: str,
    *,
    npc_id: str | None = None,
    max_dialogue_depth: int = DEFAULT_MAX_DIALOGUE_DEPTH,
    api_key: str | None = None,
    progress_callback: ProgressCallback | None = None,
) -> dict:
    """Generate one NPC for the project and store it as revision r1.

    `progress_callback(stage)` is called with "generating", "validating", "saving" and
    "completed". Without `npc_id`, the model's id is made unique within the project; an
    explicit one is used as given, and storing it fails if it is taken. Errors are not caught:
    GenerationFailed, Gemini errors, GenerationDeadlineExceeded and storage errors."""

    def progress(stage: str) -> None:
        if progress_callback is not None:
            progress_callback(stage)

    progress("generating")
    world_spec = store.get_project(owner_id, project_id).world_spec.document
    generation = generate_npc(
        world_spec, concept, max_dialogue_depth=max_dialogue_depth, npc_id=npc_id, api_key=api_key
    )

    progress("validating")
    # Another job of the same project may take the same name between the look-up and the save.
    # That only happens to a name chosen here, so the look-up is repeated for a few rounds.
    rounds = _ID_ROUNDS if npc_id is None else 1
    refused: set[str] = set()
    for attempt in range(rounds):
        document = generation.document
        if npc_id is None:
            taken = {revision.document.npc_id.lower() for revision in store.list_npcs(owner_id, project_id)}
            unique = _free_npc_id(document.npc_id, taken | refused)
            if unique != document.npc_id:
                document = _with_npc_id(document, unique)
        report = validate_npc(document, world_spec, max_depth=max_dialogue_depth, notes=generation.notes)
        if attempt == 0:
            progress("saving")
        try:
            revision = store.create_npc(owner_id, project_id, document, reason="generated", validation=report)
            break
        except (AlreadyExistsError, InvalidRequestError):
            # Taken (or a case twin of one taken) since the look-up. Anything else goes up at once.
            if attempt == rounds - 1:
                raise
            refused.add(document.npc_id.lower())

    progress("completed")
    return {
        "project_id": project_id,
        "npc_id": revision.document.npc_id,
        "revision_id": revision.revision_id,
        "validation": report,
        "metrics": generation.metrics,
    }


# --- Jobs ------------------------------------------------------------------------------


def _now() -> str:
    return datetime.now(UTC).isoformat()


def validation_summary(report: dict) -> dict:
    return {
        "production_readiness": report["production_readiness"],
        "overall_score": report["overall_score"],
        "issue_count": report["issue_count"],
        "issues_by_severity": {severity: len(items) for severity, items in report["issues_by_severity"].items()},
    }


def failure_of(exc: BaseException) -> tuple[str, str]:
    """(error_code, message fit for a response) of a failed run. Details stay in the log."""
    if isinstance(exc, GenerationFailed):
        return "generation_failed", GENERATION_FAILED_MESSAGE
    if isinstance(exc, genai_errors.APIError):
        code = getattr(exc, "code", None)
        if code == 429:
            return "quota_exceeded", public_error_message(exc)
        if code in (400, 401, 403):
            return "api_rejected", public_error_message(exc)
    elif isinstance(exc, AlreadyExistsError):
        return "conflict", ALREADY_EXISTS_MESSAGE
    elif isinstance(exc, NotFoundError):
        return "storage_error", NOT_FOUND_MESSAGE
    elif isinstance(exc, _STORAGE_ERRORS):
        # Fixed texts of the storage layer: what to delete, or that a retry may work.
        return "storage_error", str(exc)[:_MAX_MESSAGE_CHARS]
    return "internal_error", GENERATION_FAILED_MESSAGE


class V2JobManager:
    """Runs generation pipelines in background threads and keeps their state.

    `store_getter` is called whenever the current DocumentStore is needed, so a store that is
    replaced later (as the tests do) is followed. With persistence on and a file store, each
    job is also a file under the store's root, and a restart recovers them: unfinished jobs
    become FAILED, and finished ones stay only while their NPC is stored."""

    def __init__(
        self,
        orchestrator,
        store_getter: Callable[[], DocumentStore],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.orchestrator = orchestrator
        self._store_getter = store_getter
        self._clock = clock
        self._jobs: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._threads: dict[str, threading.Thread] = {}
        self._closed = False
        self._recover()

    # --- public ------------------------------------------------------------------------

    def has_model_api_key(self) -> bool:
        """Whether the server itself has a key (a request may bring its own)."""
        return self.orchestrator.has_model_api_key()

    def submit(
        self,
        owner_id: str,
        project_id: str,
        concept: str,
        *,
        npc_id: str | None = None,
        max_dialogue_depth: int = DEFAULT_MAX_DIALOGUE_DEPTH,
        api_key: str | None = None,
    ) -> dict:
        """Start a job and return its public form, or {"status": "REJECTED", "reason",
        "retry_after", "error"} when the shared generation limits are used up."""
        if self._closed:
            raise RuntimeError("The v2 job manager was shut down.")
        rejection = self.orchestrator.try_acquire_generation(owner_id)
        if rejection is not None:
            message = (
                "Generation rate limit exceeded. Please retry after the indicated delay."
                if rejection["reason"] == "rate_limit"
                else "Too many active generations. Please retry after another generation finishes."
            )
            return {"status": "REJECTED", "error": message, **rejection}

        # From here on the slot is ours: whatever fails before the worker owns it gives it back.
        job_id = uuid4().hex
        job = None
        try:
            store = self._store_getter()
            now = _now()
            job = {
                "job_id": job_id,
                "status": "QUEUED",
                "stage": "queued",
                "project_id": project_id,
                "result_ref": None,
                "validation_summary": None,
                "metrics": None,
                "error": None,
                "error_code": None,
                "message": _STAGE_MESSAGES["queued"],
                "created_at": now,
                "updated_at": now,
                "finished_at": None,
                "_owner_id": owner_id,
                "_path": self._state_path(store, job_id),
            }
            thread = threading.Thread(
                target=self._run,
                args=(job_id, store, owner_id, project_id, concept, npc_id, max_dialogue_depth, api_key),
                name=f"npc-v2-generation-{job_id[:8]}",
                daemon=True,
            )
            with self._lock:
                # Checked under the lock shutdown() takes, so that no job is accepted after it
                # has collected the threads to wait for.
                if self._closed:
                    raise RuntimeError("The v2 job manager was shut down.")
                self._purge_locked()
                self._jobs[job_id] = job
                self._threads[job_id] = thread
                self._write_state(job)
                self._purge_locked()
                response = self._public(job)
                # Last, still under the lock: every registered thread has been started, so
                # neither shutdown() nor the clean-up of finished threads can meet one that
                # has not.
                thread.start()
                self._threads = {key: item for key, item in self._threads.items() if item.is_alive() or item is thread}
        except BaseException:
            with self._lock:
                self._jobs.pop(job_id, None)
                self._threads.pop(job_id, None)
                if job is not None:
                    self._delete_state(job)
            self.orchestrator.release_generation_slot()
            raise
        return response

    def shutdown(self, wait: bool = True) -> None:
        """Refuse new jobs and, with `wait`, block until every running job has ended (its
        generation slot is given back and its last state is written). Jobs end on their own,
        by the job deadline at the latest; this never interrupts one."""
        with self._lock:
            self._closed = True
            threads = list(self._threads.values())
        if wait:
            for thread in threads:
                if thread is not threading.current_thread() and thread.ident is not None:
                    thread.join()

    def get(self, job_id: str, owner_id: str) -> dict | None:
        """The public job, or None when it does not exist or belongs to another session."""
        with self._lock:
            self._purge_locked()
            job = self._jobs.get(job_id)
            if job is None or job.get("_owner_id") != owner_id:
                return None
            return self._public(job)

    # --- worker ------------------------------------------------------------------------

    def _run(
        self,
        job_id: str,
        store: DocumentStore,
        owner_id: str,
        project_id: str,
        concept: str,
        npc_id: str | None,
        max_dialogue_depth: int,
        api_key: str | None,
    ) -> None:
        def progress(stage: str) -> None:
            # "completed" is set together with the result below.
            if stage in _STAGE_MESSAGES:
                self._set(job_id, status="RUNNING", stage=stage, message=_STAGE_MESSAGES[stage])

        deadline_seconds = 0.0
        try:
            deadline_seconds = get_job_deadline_seconds()
            with deadline(deadline_seconds):
                result = run_generate_npc_pipeline(
                    store,
                    owner_id,
                    project_id,
                    concept,
                    npc_id=npc_id,
                    max_dialogue_depth=max_dialogue_depth,
                    api_key=api_key,
                    progress_callback=progress,
                )
            self._set(
                job_id,
                status="COMPLETED",
                stage="completed",
                result_ref={key: result[key] for key in ("project_id", "npc_id", "revision_id")},
                validation_summary=validation_summary(result["validation"]),
                metrics=result["metrics"],
                message=COMPLETED_MESSAGE,
            )
        except GenerationDeadlineExceeded as exc:
            log_generation_failure(f"v2 generation job {job_id} exceeded its deadline", exc, api_key)
            self._fail(job_id, "timeout", job_deadline_message(deadline_seconds))
        except Exception as exc:
            log_generation_failure(f"v2 generation job {job_id} failed", exc, api_key)
            self._fail(job_id, *failure_of(exc))
        finally:
            self.orchestrator.release_generation_slot()

    def _fail(self, job_id: str, error_code: str, message: str) -> None:
        self._set(job_id, status="FAILED", stage="failed", error=message, error_code=error_code, message=message)

    # --- state -------------------------------------------------------------------------

    @staticmethod
    def _public(job: dict) -> dict:
        return {
            key: job[key]
            for key in (
                "job_id",
                "status",
                "stage",
                "project_id",
                "result_ref",
                "validation_summary",
                "metrics",
                "error",
                "error_code",
                "message",
                "created_at",
                "updated_at",
            )
        }

    def _set(self, job_id: str, **updates: object) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.update(updates)
            now = _now()
            job["updated_at"] = now
            if job["status"] in _FINISHED:
                job["finished_at"] = now
                job["_finished_at_clock"] = self._clock()
            self._write_state(job)
            self._purge_locked()

    def _purge_locked(self) -> None:
        """Forget finished jobs after job_retention_seconds, and the oldest finished ones
        beyond max_retained_jobs."""
        now = self._clock()
        retention = self.orchestrator.job_retention_seconds
        finished = sorted(
            (job["_finished_at_clock"], job_id)
            for job_id, job in self._jobs.items()
            if job.get("_finished_at_clock") is not None
        )
        for finished_at, job_id in finished:
            if now - finished_at >= retention:
                self._delete_state(self._jobs.pop(job_id))
        finished = [(at, job_id) for at, job_id in finished if job_id in self._jobs]
        while len(self._jobs) > self.orchestrator.max_retained_jobs and finished:
            _, job_id = finished.pop(0)
            self._delete_state(self._jobs.pop(job_id))

    # --- files -------------------------------------------------------------------------

    def _state_path(self, store: DocumentStore, job_id: str) -> Path | None:
        root = getattr(store.backend, "root", None)
        if not self.orchestrator.persist_job_state or store.mode != "file" or root is None:
            return None
        return Path(root) / JOB_DIRECTORY / f"{job_id}.json"

    def _write_state(self, job: dict) -> None:
        path = job.get("_path")
        if path is None:
            return
        state = {key: value for key, value in job.items() if key in _PERSISTED_FIELDS}
        temporary = path.with_suffix(".tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
            os.replace(temporary, path)
        except OSError:
            logger.warning("Could not save the state of v2 generation job %s.", job["job_id"])
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    def _delete_state(self, job: dict) -> None:
        path = job.get("_path")
        if path is None:
            return
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not remove the state file of v2 generation job %s.", job["job_id"])

    # --- recovery ----------------------------------------------------------------------

    def _recover(self) -> None:
        """Load the job files of the current store. Runs once, when the manager is created."""
        try:
            store = self._store_getter()
        except Exception:
            return
        if not self.orchestrator.persist_job_state or store.mode != "file":
            return
        directory = Path(store.backend.root) / JOB_DIRECTORY
        try:
            paths = sorted(directory.glob("*.json"))
        except OSError:
            return
        for path in paths:
            job = self._load(path, store)
            if job is not None:
                self._jobs[job["job_id"]] = job
                self._write_state(job)
        with self._lock:
            self._purge_locked()

    def _load(self, path: Path, store: DocumentStore) -> dict | None:
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if (
            not isinstance(saved, dict)
            or saved.get("job_id") != path.stem
            or not JOB_ID_PATTERN.fullmatch(path.stem)
            or saved.get("status") not in JOB_STATUSES
            or not isinstance(saved.get("_owner_id"), str)
            or not isinstance(saved.get("project_id"), str)
        ):
            return None

        def text(name: str) -> str | None:
            return saved[name] if isinstance(saved.get(name), str) else None

        def mapping(name: str) -> dict | None:
            return saved[name] if isinstance(saved.get(name), dict) else None

        now = _now()
        job = {
            "job_id": path.stem,
            "status": saved["status"],
            "stage": text("stage") or "failed",
            "project_id": saved["project_id"],
            "result_ref": mapping("result_ref"),
            "validation_summary": mapping("validation_summary"),
            "metrics": mapping("metrics"),
            "error": text("error"),
            "error_code": text("error_code"),
            "message": text("message"),
            "created_at": text("created_at") or now,
            "updated_at": text("updated_at") or now,
            "finished_at": text("finished_at"),
            "_owner_id": saved["_owner_id"],
            "_path": path,
        }
        if job["status"] in ("QUEUED", "RUNNING"):
            self._mark_failed(job, "interrupted", INTERRUPTED_MESSAGE)
        elif job["status"] == "COMPLETED" and not self._result_is_stored(store, job):
            self._mark_failed(job, "result_missing", RESULT_MISSING_MESSAGE)
        if job["status"] in _FINISHED:
            job["_finished_at_clock"] = self._clock() - self._age_seconds(job["finished_at"])
            if job["finished_at"] is None:
                job["finished_at"] = now
        return job

    @staticmethod
    def _mark_failed(job: dict, error_code: str, message: str) -> None:
        now = _now()
        job.update(
            status="FAILED",
            stage="failed",
            result_ref=None,
            validation_summary=None,
            error=message,
            error_code=error_code,
            message=message,
            updated_at=now,
            finished_at=now,
        )

    @staticmethod
    def _result_is_stored(store: DocumentStore, job: dict) -> bool:
        reference = job.get("result_ref")
        if not isinstance(reference, dict):
            return False
        names = [reference.get(key) for key in ("project_id", "npc_id", "revision_id")]
        if not all(isinstance(name, str) and name for name in names):
            return False  # a damaged file must not fall back to "the latest revision"
        try:
            store.get_npc(job["_owner_id"], *names)
        except StorageError:
            return False
        return True

    @staticmethod
    def _age_seconds(finished_at: str | None) -> float:
        try:
            return max(0.0, time.time() - datetime.fromisoformat(finished_at).timestamp())
        except (TypeError, ValueError, OverflowError):
            return 0.0


_PERSISTED_FIELDS = frozenset(
    {
        "job_id",
        "status",
        "stage",
        "project_id",
        "result_ref",
        "validation_summary",
        "metrics",
        "error",
        "error_code",
        "message",
        "created_at",
        "updated_at",
        "finished_at",
        "_owner_id",
    }
)


def create_v2_jobs(orchestrator, store_getter: Callable[[], DocumentStore]) -> V2JobManager:
    return V2JobManager(orchestrator, store_getter)
