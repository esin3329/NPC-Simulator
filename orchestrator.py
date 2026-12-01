import json
import logging
import math
import os
import re
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError

from design_agent import run_design_agent
from developer_agent import run_developer_agent
from gemini_client import (
    GenerationDeadlineExceeded,
    deadline,
    get_job_deadline_seconds,
    get_model_name,
    is_transient_error,
    remaining_seconds,
)
from bulk_generator import run_bulk_generator
from qa_agent import find_unity_class_name, run_qa_agent, run_self_healing_agent, strip_code_fence
from schemas import GenerateNpcRequest, NpcBlueprint


def load_env_file(env_path: Path | None = None) -> None:
    path = env_path or Path(__file__).resolve().parent / ".env"
    if not path.exists():
        return

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


logger = logging.getLogger("npc_simulator")

GENERATION_FAILED_MESSAGE = "Generation failed due to an upstream model or server error. Please retry."
QUOTA_EXCEEDED_MESSAGE = "Gemini API quota exceeded (429). Retry later or use another API key."
API_REQUEST_REJECTED_MESSAGE = (
    "Gemini API rejected the request (HTTP {code}). Check the API key or request settings."
)


def public_error_message(exc: BaseException) -> str:
    """Map an exception to a message that is safe to show users.

    Quota and key/request rejections are the failures testers hit most, so they get specific
    fixed messages; everything else stays generic and the details remain in server logs."""
    try:
        from google.genai import errors as genai_errors
    except ImportError:  # pragma: no cover - google-genai is a hard dependency
        genai_errors = None

    if genai_errors is not None and isinstance(exc, genai_errors.APIError):
        code = getattr(exc, "code", None)
        if code == 429:
            return QUOTA_EXCEEDED_MESSAGE
        if code in {400, 401, 403}:
            return API_REQUEST_REJECTED_MESSAGE.format(code=code)
    return GENERATION_FAILED_MESSAGE


def interruption_reason(exc: BaseException) -> str | None:
    """Why a step after code generation may be abandoned without losing the result:
    "deadline", "error" (a transient error that outlasted its retries), or None when the
    failure is permanent and the user needs to see it."""
    if isinstance(exc, GenerationDeadlineExceeded):
        return "deadline"
    return "error" if is_transient_error(exc) else None


_REASON_TEXT = {"deadline": "time limit reached", "error": "temporary model error"}


def job_deadline_message(seconds: float) -> str:
    limit = f"{seconds / 60:.0f}-minute" if seconds % 60 == 0 else f"{seconds:.0f}-second"
    return f"Generation exceeded the {limit} limit. Please retry."


def log_generation_failure(context: str, exc: BaseException, secret: str | None) -> None:
    """Log a failure with its traceback, with the user's API key removed from every line.

    SDK and transport errors can echo request details, and the README promises that client
    API keys never reach logs."""
    text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    if secret:
        text = text.replace(secret, "[REDACTED]")
    logger.error("%s\n%s", context, text.rstrip())


def _default_persist_generations() -> str:
    # Cloud Run sets K_SERVICE. Its container filesystem is in-memory and per instance, so
    # persistence is opt-in there unless explicitly configured.
    return "false" if os.getenv("K_SERVICE") else "true"


class Orchestrator:
    MAX_HEALING_ATTEMPTS = 3
    MAX_DESIGN_RETRIES = 2
    # Bonus dialogue is optional, so it is not started with less time than this left.
    BONUS_MIN_BUDGET_SECONDS = 30

    def __init__(self, output_dir: Path | None = None) -> None:
        load_env_file()
        self.output_dir = output_dir or Path(__file__).resolve().parent / "outputs" / "generations"
        self._jobs: dict[str, dict] = {}
        self._jobs_lock = threading.Lock()
        self._generation_lock = threading.Lock()
        self._active_generations = 0
        self._generation_attempts: dict[str, list[float]] = {}
        self.max_active_generations = max(1, int(os.getenv("MAX_ACTIVE_JOBS", "2")))
        self.max_generations_per_hour = max(1, int(os.getenv("MAX_GENERATIONS_PER_HOUR", "10")))
        self.max_healing_attempts = int(os.getenv("MAX_HEALING_ATTEMPTS", str(self.MAX_HEALING_ATTEMPTS)))
        self.bonus_dialogue_count = int(os.getenv("BONUS_DIALOGUE_COUNT", "10"))
        self.persist_generations = os.getenv("PERSIST_GENERATIONS", _default_persist_generations()).lower() not in {"0", "false", "no"}
        self.persist_job_state = os.getenv(
            "PERSIST_GENERATION_JOBS",
            "true" if self.persist_generations else "false",
        ).lower() not in {"0", "false", "no"}
        self.job_retention_seconds = max(60, int(os.getenv("JOB_RETENTION_SECONDS", "3600")))
        self.max_retained_jobs = max(self.max_active_generations, int(os.getenv("MAX_RETAINED_JOBS", "100")))
        self.job_store_dir = self.output_dir / ".jobs"
        self.job_state_writable = True
        self._job_executor = ThreadPoolExecutor(
            max_workers=self.max_active_generations,
            thread_name_prefix="npc-generation",
        )
        if self.persist_job_state:
            self._load_persisted_jobs()

    def has_model_api_key(self, request: GenerateNpcRequest | None = None) -> bool:
        return bool(
            (request and request.client_api_key)
            or os.getenv("GEMINI_API_KEY")
            or os.getenv("GOOGLE_API_KEY")
        )

    def try_acquire_generation(self, owner_id: str | None) -> dict | None:
        owner_key = owner_id or "__local__"
        now = time.monotonic()
        with self._generation_lock:
            if self._active_generations >= self.max_active_generations:
                return {"reason": "capacity", "retry_after": 2}

            attempts = self._generation_attempts.pop(owner_key, [])
            cutoff = now - 3600
            attempts = [attempt for attempt in attempts if attempt > cutoff]
            if len(attempts) >= self.max_generations_per_hour:
                self._generation_attempts[owner_key] = attempts
                return {
                    "reason": "rate_limit",
                    "retry_after": max(1, math.ceil(3600 - (now - attempts[0]))),
                }

            attempts.append(now)
            self._generation_attempts[owner_key] = attempts
            if len(self._generation_attempts) > 10_000:
                self._generation_attempts.pop(next(iter(self._generation_attempts)))
            self._active_generations += 1
            return None

    def release_generation_slot(self) -> None:
        with self._generation_lock:
            self._active_generations = max(0, self._active_generations - 1)

    def _job_state_path(self, job_id: str) -> Path:
        return self.job_store_dir / f"{job_id}.json"

    def _write_job_state(self, job: dict) -> None:
        if not self.persist_job_state:
            return
        persisted_fields = (
            "job_id",
            "status",
            "stage",
            "created_at",
            "updated_at",
            "finished_at",
            "generation_id",
            "error",
            "message",
            "_owner_id",
        )
        state = {key: job[key] for key in persisted_fields if key in job}
        path = self._job_state_path(job["job_id"])
        temporary_path = path.with_suffix(".tmp")
        try:
            self.job_store_dir.mkdir(parents=True, exist_ok=True)
            temporary_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
            os.replace(temporary_path, path)
            self.job_state_writable = True
        except OSError:
            self.job_state_writable = False
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _delete_job_state(self, job_id: str) -> None:
        if not self.persist_job_state:
            return
        try:
            self._job_state_path(job_id).unlink(missing_ok=True)
        except OSError:
            self.job_state_writable = False

    def _purge_jobs_locked(self) -> None:
        now = time.monotonic()
        expired = [
            job_id
            for job_id, job in self._jobs.items()
            if job.get("_finished_monotonic") is not None
            and now - job["_finished_monotonic"] >= self.job_retention_seconds
        ]
        for job_id in expired:
            self._jobs.pop(job_id, None)
            self._delete_job_state(job_id)

        finished = sorted(
            (
                (job.get("_finished_monotonic", now), job_id)
                for job_id, job in self._jobs.items()
                if job.get("_finished_monotonic") is not None
            )
        )
        while len(self._jobs) > self.max_retained_jobs and finished:
            _, job_id = finished.pop(0)
            self._jobs.pop(job_id, None)
            self._delete_job_state(job_id)

    def _load_persisted_jobs(self) -> None:
        try:
            paths = sorted(self.job_store_dir.glob("*.json"))
        except OSError:
            self.job_state_writable = False
            return

        for path in paths:
            job_id = path.stem
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job_id):
                continue
            try:
                job = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(job, dict) or job.get("job_id") != job_id:
                continue
            if job.get("status") not in {"QUEUED", "RUNNING", "COMPLETED", "FAILED"}:
                continue

            job["result"] = None
            if job["status"] in {"QUEUED", "RUNNING"}:
                message = "The worker stopped before this job completed. Start a new generation."
                job.update(
                    status="FAILED",
                    stage="failed",
                    error=message,
                    message=message,
                    updated_at=datetime.now(UTC).isoformat(),
                    finished_at=datetime.now(UTC).isoformat(),
                )
            elif job["status"] == "COMPLETED":
                result = self.get_generation(job.get("generation_id"), owner_id=job.get("_owner_id"))
                if result is None:
                    message = "The completed result was not persisted and is no longer available."
                    job.update(
                        status="FAILED",
                        stage="failed",
                        error=message,
                        message=message,
                        updated_at=datetime.now(UTC).isoformat(),
                        finished_at=datetime.now(UTC).isoformat(),
                    )
                else:
                    result.pop("input", None)
                    job["result"] = result

            if job["status"] in {"COMPLETED", "FAILED"} and not job.get("finished_at"):
                job["finished_at"] = datetime.now(UTC).isoformat()
            try:
                finished_at = datetime.fromisoformat(job["finished_at"]).timestamp()
                finished_age = max(0.0, time.time() - finished_at)
            except (KeyError, TypeError, ValueError, OverflowError):
                finished_age = 0.0
                if job["status"] in {"COMPLETED", "FAILED"}:
                    job["finished_at"] = datetime.now(UTC).isoformat()
            if job["status"] in {"COMPLETED", "FAILED"}:
                job["_finished_monotonic"] = time.monotonic() - finished_age
            self._jobs[job_id] = job
            self._write_job_state(job)

        self._purge_jobs_locked()

    def health_status(self) -> dict:
        checks = {
            "gemini_api_key": self.has_model_api_key(),
            "generation_storage_writable": not self.persist_generations,
            "generation_job_store_writable": not self.persist_job_state,
        }

        if self.persist_generations:
            try:
                self.output_dir.mkdir(parents=True, exist_ok=True)
                probe_path = self.output_dir / ".healthcheck"
                probe_path.write_text("ok", encoding="utf-8")
                probe_path.unlink(missing_ok=True)
                checks["generation_storage_writable"] = True
            except OSError:
                checks["generation_storage_writable"] = False

        if self.persist_job_state:
            try:
                self.job_store_dir.mkdir(parents=True, exist_ok=True)
                probe_path = self.job_store_dir / ".healthcheck"
                probe_path.write_text("ok", encoding="utf-8")
                probe_path.unlink(missing_ok=True)
                self.job_state_writable = True
                checks["generation_job_store_writable"] = True
            except OSError:
                self.job_state_writable = False
                checks["generation_job_store_writable"] = False

        return {
            "status": "ok" if all(checks.values()) else "degraded",
            "checks": checks,
            "config": {
                "persist_generations": self.persist_generations,
                "persist_generation_jobs": self.persist_job_state,
                "max_active_generations": self.max_active_generations,
                "max_generations_per_hour": self.max_generations_per_hour,
                "max_retained_jobs": self.max_retained_jobs,
                "job_retention_seconds": self.job_retention_seconds,
                "max_healing_attempts": self.max_healing_attempts,
                "bonus_dialogue_count": self.bonus_dialogue_count,
            },
        }

    def _validate_blueprint(
        self,
        raw_blueprint: str,
        max_dialogue_depth: int = 3,
    ) -> tuple[str | None, str | None]:
        if not isinstance(raw_blueprint, str):
            return None, "Blueprint response must be text."
        try:
            parsed = json.loads(raw_blueprint)
        except json.JSONDecodeError as exc:
            return None, f"Blueprint JSON parsing failed: {exc.msg} at line {exc.lineno}, column {exc.colno}."

        try:
            model = NpcBlueprint.model_validate(
                parsed,
                context={"max_dialogue_depth": max_dialogue_depth},
            )
        except ValidationError as exc:
            details = "; ".join(
                f"{'.'.join(str(part) for part in error['loc']) or 'blueprint'}: {error['msg']}"
                for error in exc.errors()
            )
            return None, f"Blueprint validation failed: {details}"

        return model.model_dump_json(indent=2), None

    def _build_metrics(
        self,
        started_at: float,
        healing_attempts: int,
        model_calls: int,
        final_status: str,
    ) -> dict:
        return {
            "latency_ms": round((time.perf_counter() - started_at) * 1000),
            "healing_attempts": healing_attempts,
            "model_calls": model_calls,
            "final_status": final_status,
        }

    def _build_unity_metadata(self, blueprint: str, code: str) -> dict:
        try:
            parsed = json.loads(blueprint)
        except json.JSONDecodeError:
            parsed = {}

        system_name = parsed.get("npc_profile", {}).get("system_name") or "generated_npc"
        fallback_class = "".join(part.capitalize() for part in re.split(r"[^a-zA-Z0-9]+", system_name) if part)
        fallback_class = f"{fallback_class or 'GeneratedNpc'}Controller"
        class_name = find_unity_class_name(code) or fallback_class
        return {
            "class_name": class_name,
            "recommended_filename": f"{class_name}.cs",
            "engine": "Unity",
            "language": "C#",
        }

    def _build_result_summary(self, payload: dict) -> dict:
        try:
            blueprint = json.loads(payload.get("blueprint") or "{}")
        except json.JSONDecodeError:
            blueprint = {}

        profile = blueprint.get("npc_profile", {})
        nodes = blueprint.get("dialogue_system", {}).get("nodes", {})
        states = profile.get("base_states", [])
        bonus_assets = payload.get("bonus_assets", [])
        qa_report = payload.get("qa_report", {}) or {}
        issues_by_severity = qa_report.get("issues_by_severity", {}) or {}
        critical_issues = issues_by_severity.get("critical", [])

        return {
            "display_name": profile.get("display_name") or "Untitled NPC",
            "system_name": profile.get("system_name") or "",
            "faction": profile.get("faction") or "",
            "state_count": len(states) if isinstance(states, list) else 0,
            "dialogue_count": (len(nodes) if isinstance(nodes, dict) else 0)
            + (len(bonus_assets) if isinstance(bonus_assets, list) else 0),
            "qa_status": qa_report.get("status") or payload.get("status"),
            "issue_count": qa_report.get("issue_count", 0),
            "critical_issue_count": len(critical_issues) if isinstance(critical_issues, list) else 0,
            "production_readiness": qa_report.get("production_readiness") or "UNKNOWN",
            "healing_attempts": payload.get("metrics", {}).get("healing_attempts", 0),
            "latency_ms": payload.get("metrics", {}).get("latency_ms", 0),
            "model_calls": payload.get("metrics", {}).get("model_calls", 0),
        }

    def _save_generation(self, generation_id: str, payload: dict, owner_id: str | None = None) -> None:
        if not self.persist_generations:
            return

        self.output_dir.mkdir(parents=True, exist_ok=True)
        target = self.output_dir / f"{generation_id}.json"
        stored_payload = dict(payload)
        if owner_id is not None:
            stored_payload["_owner_id"] = owner_id
        target.write_text(json.dumps(stored_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def _safe_request_dump(self, request: GenerateNpcRequest) -> dict:
        return request.model_dump(exclude={"client_api_key"})

    def list_generations(self, owner_id: str | None = None) -> list[dict]:
        if not self.output_dir.exists():
            return []

        generations = []
        for path in sorted(self.output_dir.glob("*.json"), reverse=True):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(payload, dict):
                continue
            if owner_id is not None and payload.get("_owner_id") != owner_id:
                continue
            generations.append(
                {
                    "generation_id": payload.get("generation_id", path.stem),
                    "created_at": payload.get("created_at"),
                    "status": payload.get("status"),
                    "metrics": payload.get("metrics", {}),
                    "summary": payload.get("summary") or self._build_result_summary(payload),
                    "unity_metadata": payload.get("unity_metadata", {}),
                    "input": payload.get("input", {}),
                }
            )
        return generations

    def get_generation(self, generation_id: str, owner_id: str | None = None) -> dict | None:
        if not generation_id or "/" in generation_id or "\\" in generation_id:
            return None

        path = self.output_dir / f"{generation_id}.json"
        if not path.exists():
            return None

        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        if owner_id is not None and payload.get("_owner_id") != owner_id:
            return None
        payload.pop("_owner_id", None)
        return payload

    @staticmethod
    def _public_job(job: dict) -> dict:
        return {
            key: value
            for key, value in job.items()
            if key not in {"_owner_id", "_finished_monotonic"}
        }

    def _set_job(self, job_id: str, **updates: object) -> None:
        with self._jobs_lock:
            job = self._jobs.get(job_id)
            if not job:
                return
            job.update(updates)
            now = datetime.now(UTC).isoformat()
            job["updated_at"] = now
            if job.get("status") in {"COMPLETED", "FAILED"}:
                job["finished_at"] = now
                job["_finished_monotonic"] = time.monotonic()
            self._write_job_state(job)
            self._purge_jobs_locked()
    def create_generation_job(self, request: GenerateNpcRequest, owner_id: str | None = None) -> dict:
        rejection = self.try_acquire_generation(owner_id)
        if rejection is not None:
            message = (
                "Generation rate limit exceeded. Please retry after the indicated delay."
                if rejection["reason"] == "rate_limit"
                else "Too many active generations. Please retry after another generation finishes."
            )
            return {
                "status": "REJECTED",
                "error": message,
                **rejection,
                "max_active_generations": self.max_active_generations,
            }

        job_id = uuid4().hex
        now = datetime.now(UTC).isoformat()
        job = {
            "job_id": job_id,
            "status": "QUEUED",
            "stage": "queued",
            "created_at": now,
            "updated_at": now,
            "generation_id": None,
            "result": None,
            "error": None,
        }
        if owner_id is not None:
            job["_owner_id"] = owner_id
        with self._jobs_lock:
            self._purge_jobs_locked()
            self._jobs[job_id] = job
            self._write_job_state(job)
            self._purge_jobs_locked()
            response = self._public_job(dict(job))

        try:
            self._job_executor.submit(self._run_generation_job, job_id, request, owner_id)
        except Exception:
            with self._jobs_lock:
                self._jobs.pop(job_id, None)
                self._delete_job_state(job_id)
            self.release_generation_slot()
            raise
        return response

    def get_generation_job(self, job_id: str, owner_id: str | None = None) -> dict | None:
        with self._jobs_lock:
            self._purge_jobs_locked()
            job = self._jobs.get(job_id)
            if not job or (owner_id is not None and job.get("_owner_id") != owner_id):
                return None
            return self._public_job(dict(job))

    def _run_generation_job(
        self,
        job_id: str,
        request: GenerateNpcRequest,
        owner_id: str | None,
    ) -> None:
        def progress(stage: str, message: str) -> None:
            self._set_job(job_id, status="RUNNING", stage=stage, message=message)

        deadline_seconds = get_job_deadline_seconds()
        try:
            with deadline(deadline_seconds):
                result = self.execute_pipeline(request, progress_callback=progress, owner_id=owner_id)
            self._set_job(
                job_id,
                status="COMPLETED",
                stage="saved",  # the dashboard keys its final step off this value
                generation_id=result.get("generation_id"),
                result=result,
                message=(
                    "Generation saved."
                    if self.persist_generations
                    else "Generation completed. Not stored on this server; download the full bundle to keep it."
                ),
            )
        except GenerationDeadlineExceeded as exc:
            log_generation_failure(f"Generation job {job_id} exceeded its deadline", exc, request.client_api_key)
            message = job_deadline_message(deadline_seconds)
            self._set_job(job_id, status="FAILED", stage="failed", error=message, message=message)
        except Exception as exc:
            # Details stay in server logs; SDK errors can include request internals.
            log_generation_failure(f"Generation job {job_id} failed", exc, request.client_api_key)
            message = public_error_message(exc)
            self._set_job(job_id, status="FAILED", stage="failed", error=message, message=message)
        finally:
            self.release_generation_slot()

    def execute_pipeline(
        self,
        request: GenerateNpcRequest,
        progress_callback=None,
        owner_id: str | None = None,
    ) -> dict:
        started_at = time.perf_counter()
        generation_id = uuid4().hex
        created_at = datetime.now(UTC).isoformat()
        logs = []
        model_calls = 0
        healing_attempts = 0
        blueprint = None
        last_blueprint_error = None
        last_raw_blueprint = None
        api_key = request.client_api_key

        if progress_callback:
            progress_callback("design", "Design Agent is building the NPC blueprint.")

        validation_feedback = []
        for attempt in range(1, self.MAX_DESIGN_RETRIES + 2):
            last_raw_blueprint = run_design_agent(
                user_prompt=request.user_prompt,
                genre=request.world_setting.genre,
                lore_summary=request.world_setting.lore_summary,
                max_dialogue_depth=request.max_dialogue_depth,
                validation_errors=validation_feedback,
                api_key=api_key,
            )
            model_calls += 1
            blueprint, last_blueprint_error = self._validate_blueprint(
                last_raw_blueprint,
                max_dialogue_depth=request.max_dialogue_depth,
            )
            if blueprint:
                logs.append(f"Design complete via {get_model_name()} on attempt {attempt}.")
                break

            logs.append(f"Design validation attempt {attempt} failed: {last_blueprint_error}")
            validation_feedback.append(last_blueprint_error or "Blueprint validation failed.")

        if not blueprint:
            qa_report = run_qa_agent(
                last_raw_blueprint or "{}",
                "",
                attempt=1,
                max_dialogue_depth=request.max_dialogue_depth,
            )
            if last_blueprint_error and last_blueprint_error not in qa_report["issues"]:
                qa_report["issues"].insert(0, last_blueprint_error)
            qa_report["issue_count"] = len(qa_report["issues"])
            qa_report["status"] = "FAILED"
            qa_report["schema_valid"] = False
            qa_report["production_readiness"] = "FAILED"
            qa_report["overall_score"] = 0
            qa_report["issues_by_severity"]["critical"] = qa_report["issues_by_severity"].get("critical", [])
            if last_blueprint_error and last_blueprint_error not in qa_report["issues_by_severity"]["critical"]:
                qa_report["issues_by_severity"]["critical"].insert(0, last_blueprint_error)
            final_status = "NEEDS_REVIEW"
            metrics = self._build_metrics(started_at, healing_attempts, model_calls, final_status)
            payload = {
                "generation_id": generation_id,
                "created_at": created_at,
                "status": final_status,
                "logs": logs,
                "blueprint": "{}",
                "code": "",
                "qa_report": qa_report,
                "self_healing": [qa_report],
                "bonus_assets": [],
                "metrics": metrics,
            }
            payload["unity_metadata"] = self._build_unity_metadata(payload["blueprint"], payload["code"])
            payload["summary"] = self._build_result_summary(payload)
            bundle = {"input": self._safe_request_dump(request), **payload}
            self._save_generation(generation_id, bundle, owner_id=owner_id)
            return payload

        if progress_callback:
            progress_callback("code", "Developer Agent is generating the Unity controller.")
        code = strip_code_fence(run_developer_agent(blueprint, api_key=api_key))
        model_calls += 1
        logs.append(f"C# code generated via {get_model_name()}.")

        if progress_callback:
            progress_callback("qa", "QA Agent is checking blueprint structure and static C# readiness.")
        qa_report = run_qa_agent(blueprint, code, attempt=1, max_dialogue_depth=request.max_dialogue_depth)
        logs.append(f"QA Agent static validation attempt 1: {qa_report['status']}.")

        healing_reports = [qa_report]
        healing_interrupted = None
        for attempt in range(1, self.max_healing_attempts + 1):
            if qa_report["status"] == "PASSED":
                break
            if qa_report["unity_code_valid"]:
                # Remaining issues are in the blueprint; the healing agent only rewrites C#,
                # so another model call cannot fix them.
                logs.append("Self-healing skipped: remaining QA issues are not in the C# code.")
                break

            logs.append(f"Self-healing iteration {attempt} started with {qa_report['issue_count']} issue(s).")
            if progress_callback:
                progress_callback("self-healing", f"Self-healing iteration {attempt} is repairing C# issues.")
            try:
                repaired = run_self_healing_agent(blueprint, code, qa_report, api_key=api_key)
            except Exception as exc:
                healing_interrupted = interruption_reason(exc)
                if healing_interrupted is None:
                    raise
                # Keep the code and QA report we already have instead of failing the run.
                log_generation_failure("Self-healing interrupted", exc, api_key)
                logs.append(
                    f"Self-healing stopped: {_REASON_TEXT[healing_interrupted]}. Keeping the last code."
                )
                model_calls += 1
                break
            code = strip_code_fence(repaired)
            model_calls += 1
            healing_attempts += 1
            qa_report = run_qa_agent(
                blueprint,
                code,
                attempt=attempt + 1,
                max_dialogue_depth=request.max_dialogue_depth,
            )
            healing_reports.append(qa_report)
            logs.append(f"QA Agent static validation attempt {attempt + 1}: {qa_report['status']}.")

        bulk_dialogues = []
        # After interrupted healing, the optional step is skipped for the same reason.
        bonus_skipped = healing_interrupted
        remaining = remaining_seconds()
        if not bonus_skipped and remaining is not None and remaining < self.BONUS_MIN_BUDGET_SECONDS:
            bonus_skipped = "deadline"
        if not bonus_skipped:
            if progress_callback:
                progress_callback("bonus-assets", "Bonus ambient dialogue batch is being generated.")
            model_calls += 1
            try:
                bulk_dialogues = run_bulk_generator(blueprint, count=self.bonus_dialogue_count, api_key=api_key)
                logs.append(f"Bonus ambient dialogues batch generated via {get_model_name()}.")
            except Exception as exc:
                # The code and QA report are the product; losing optional lines must not discard
                # them. Permanent errors (bad key, bad request) still fail the run.
                bonus_skipped = interruption_reason(exc)
                if bonus_skipped is None:
                    raise
                log_generation_failure("Bonus dialogue batch skipped", exc, api_key)
        if bonus_skipped:
            logs.append(f"Bonus ambient dialogues skipped: {_REASON_TEXT[bonus_skipped]}.")

        final_status = "SUCCESS" if qa_report["status"] == "PASSED" else "NEEDS_REVIEW"
        metrics = self._build_metrics(started_at, healing_attempts, model_calls, final_status)
        payload = {
            "generation_id": generation_id,
            "created_at": created_at,
            "status": final_status,
            "logs": logs,
            "blueprint": blueprint,
            "code": code,
            "qa_report": qa_report,
            "self_healing": healing_reports,
            "bonus_assets": bulk_dialogues,
            "metrics": metrics,
        }
        if bonus_skipped:
            payload["bonus_assets_skipped"] = bonus_skipped
        if healing_interrupted:
            payload["healing_interrupted"] = healing_interrupted
        payload["unity_metadata"] = self._build_unity_metadata(blueprint, code)
        payload["summary"] = self._build_result_summary(payload)
        bundle = {"input": self._safe_request_dump(request), **payload}
        if progress_callback:
            progress_callback(
                "saved",
                "Saving generation bundle." if self.persist_generations else "Finalizing generation bundle.",
            )
        self._save_generation(generation_id, bundle, owner_id=owner_id)
        return payload
