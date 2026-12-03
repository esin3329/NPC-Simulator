"""/api/v2: projects, NPC documents, validation, import and project bundles (design-v2.md 2.5).

Every route is scoped to the signed browser session. Generation is a job: POST .../npcs starts it
and GET /api/v2/jobs/{job_id} reports it (pipeline_v2).
"""

import asyncio
import json
import logging
import os
import re
import traceback
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Body, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect

from api_limits import CPU_RETRY_AFTER_SECONDS, env_int
from export.runtime_package import RuntimePackageError
from export.unity_zip import ExportNameError, build_unity_export
from npcdoc.convert_v1 import ConversionError, convert_v1
from npcdoc.ids import is_windows_reserved, shorten_id
from npcdoc.losses import ImportLoss
from npcdoc.models import (
    ID_PATTERN,
    NPC_ID_MAX,
    PROJECT_ID_MAX,
    NpcDocument,
    WorldSpec,
    find_reference_problems,
)
from storage.documents import (
    FILE_POLICY,
    MEMORY_POLICY,
    MEMORY_TOTAL_BYTES,
    MEMORY_TTL_SECONDS,
    AlreadyExistsError,
    CorruptDocumentError,
    DocumentStore,
    DocumentTooLargeError,
    InvalidRequestError,
    MemoryBackend,
    NotFoundError,
    OwnerQuotaError,
    PreconditionRequiredError,
    Project,
    QuotaExceededError,
    Revision,
    RevisionConflictError,
    StorageBusyError,
    StorageFullError,
    StoragePolicy,
)
from validation import validate_npc


logger = logging.getLogger("npc_simulator")

UNEXPECTED_ERROR_MESSAGE = "Unexpected server error."
STORAGE_FAILURE_MESSAGE = "Stored data could not be read or written."
_SECRET_ENV_NAMES = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "SESSION_SECRET")
# Routes with a per-session rate limit and a CPU slot. Plain reads have neither, except
# that an NPC read which has to compute its report takes a slot in the "reports" bucket
# (_npc_detail). The edit route gets its bucket when it is added.
_CPU_ROUTES = {
    ("POST", "/api/v2/validate"): "validate",
    ("POST", "/api/v2/projects/{project_id}/imports"): "imports",
    ("PUT", "/api/v2/projects/{project_id}/world-spec"): "world_spec",
    # A GET, but it validates every NPC and builds an archive.
    ("GET", "/api/v2/projects/{project_id}/exports/unity.zip"): "exports",
}
# Routes whose bodies may be large enough that only a few are received at once.
_UPLOAD_BUCKETS = {"imports"}
# Where the Unity package lives when the repository includes it.
DEFAULT_RUNTIME_DIRECTORY = Path(__file__).resolve().parent / "unity" / "com.npcsim.runtime"
# A full memory store frees room as idle sessions expire; the sweep runs about once a minute.
_STORAGE_FULL_RETRY_AFTER_SECONDS = 60
# The concept is a short brief; the general request body limit stays at 64 KB.
MAX_CONCEPT_CHARS = 4000
# Google API keys, wherever they come from.
_API_KEY_PATTERN = re.compile(r"AIza[0-9A-Za-z_\-]{20,}")


# --- Logging and unexpected errors -----------------------------------------------------


def _request_secrets(value: Any, found: set[str], depth: int = 0) -> None:
    """Values under keys that name an API key, such as client_api_key in an uploaded bundle."""
    if depth > 20:
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if "api_key" in str(key).lower() and isinstance(item, str):
                found.add(item)
            else:
                _request_secrets(item, found, depth + 1)
    elif isinstance(value, list):
        for item in value[:1000]:
            _request_secrets(item, found, depth + 1)


def log_failure(context: str, exc: BaseException, body: Any = None) -> None:
    """Log a traceback with API keys and the session secret masked. Error text can quote
    request data."""
    text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    secrets = {os.getenv(name, "") for name in _SECRET_ENV_NAMES}
    _request_secrets(body, secrets)
    # Longest first, so that a secret containing another is masked whole. Very short
    # values would blank out unrelated text.
    for secret in sorted(secrets, key=len, reverse=True):
        if len(secret) >= 8:
            text = text.replace(secret, "[REDACTED]")
    logger.error("%s\n%s", context, _API_KEY_PATTERN.sub("[REDACTED]", text).rstrip())


def _too_many_requests(wait: int) -> HTTPException:
    return HTTPException(
        status_code=429,
        detail=f"Too many requests for this operation. Retry in {wait} seconds.",
        headers={"Retry-After": str(wait)},
    )


_BUSY_MESSAGES = {
    "server": "The server is busy with other validation work. Retry shortly.",
    "owner": "Another validation of yours is still running. Retry shortly.",
}


def _busy(reason: str) -> HTTPException:
    return HTTPException(
        status_code=503,
        detail=_BUSY_MESSAGES[reason],
        headers={"Retry-After": str(CPU_RETRY_AFTER_SECONDS)},
    )


def _check_rate(request: Request, bucket: str) -> None:
    wait = request.app.state.v2_limits.rates[bucket].retry_after(request.state.owner_id)
    if wait is not None:
        raise _too_many_requests(wait)


@contextmanager
def _cpu_slot(request: Request, bucket: str):
    """One of the process-wide CPU slots (503 when this session already holds one or all
    are taken), counted against the session's `bucket`."""
    limits = request.app.state.v2_limits
    session = request.state.owner_id
    _check_rate(request, bucket)
    refused = limits.cpu_slots.acquire(session)
    if refused:
        raise _busy(refused)
    try:
        # Counted only now, so that a "busy" answer does not use up the session's quota.
        wait = limits.rates[bucket].take(session)
        if wait is not None:
            raise _too_many_requests(wait)
        yield
    finally:
        limits.cpu_slots.release(session)


_UPLOAD_BUSY_MESSAGES = {
    "server": "The server is receiving other imports. Retry shortly.",
    "owner": "Another import of yours is still in progress. Retry shortly.",
}


@contextmanager
def _upload_slot(request: Request):
    """One of the few places for a large body, held until the request ends, or 503."""
    slots = request.app.state.v2_limits.upload_slots
    session = request.state.owner_id
    refused = slots.acquire(session)
    if refused:
        raise HTTPException(
            status_code=503,
            detail=_UPLOAD_BUSY_MESSAGES[refused],
            headers={"Retry-After": str(CPU_RETRY_AFTER_SECONDS)},
        )
    try:
        yield
    finally:
        slots.release(session)


async def _run_limited(bucket: str, request: Request, handle) -> Response:
    # Refuse a session over its limit before receiving anything from it.
    _check_rate(request, bucket)
    if bucket not in _UPLOAD_BUCKETS:
        return await _receive_and_run(bucket, request, handle, None)
    with _upload_slot(request):
        return await _receive_and_run(bucket, request, handle, request.app.state.v2_limits.upload_timeout)


async def _receive_and_run(bucket: str, request: Request, handle, timeout: float | None) -> Response:
    # Receive the whole body before taking a CPU slot, so that a slow upload cannot hold
    # one. Parsing and the work itself happen while the slot is held.
    try:
        await asyncio.wait_for(request.body(), timeout)
    except TimeoutError:
        raise HTTPException(
            status_code=408, detail=f"The upload took longer than {timeout:g} seconds. Send it again."
        ) from None
    with _cpu_slot(request, bucket):
        return await handle(request)


async def _cached_json(request: Request) -> Any:
    try:
        return await request.json()
    except Exception:
        return None


class V2Route(APIRoute):
    """Every v2 route answers an unexpected error with a fixed 500 message."""

    def get_route_handler(self):
        handle = super().get_route_handler()
        path = self.path

        async def guarded(request: Request) -> Response:
            try:
                bucket = _CPU_ROUTES.get((request.method, path))
                if bucket:
                    return await _run_limited(bucket, request, handle)
                return await handle(request)
            except (StarletteHTTPException, RequestValidationError, ClientDisconnect):
                raise
            except Exception as exc:
                log_failure(f"v2 {request.method} {self.path} failed", exc, await _cached_json(request))
                return JSONResponse(status_code=500, content={"detail": UNEXPECTED_ERROR_MESSAGE})

        return guarded


router = APIRouter(prefix="/api/v2", route_class=V2Route)

BUNDLE_TYPE = "npcsim.project"
_MB = 1024 * 1024
LARGE_BODY_BYTES = 2 * _MB


def _import_body_limit(scope) -> tuple[int, str | None]:
    """As much as an owner may store, so a bundle downloaded from a server in the same mode
    can always be uploaded again."""
    store = scope["app"].state.v2_store
    limit = store.policy.max_owner_bytes
    note = f"(메모리 모드 한도 {limit / _MB:g}MB)" if store.mode == "memory" else None
    return limit, note


def _create_body_limit(scope) -> tuple[None, str]:
    """Creating keeps the general limit; the 413 says how to send a larger WorldSpec."""
    return None, "큰 World Spec은 생성 후 PUT world-spec(2MB)으로 넣으세요."


# (method, path pattern, limit). Other requests keep MAX_REQUEST_BODY_BYTES.
BODY_LIMITS = (
    ("POST", r"/api/v2/projects/?", _create_body_limit),
    ("POST", r"/api/v2/validate/?", LARGE_BODY_BYTES),
    ("PUT", r"/api/v2/projects/[^/]+/world-spec/?", LARGE_BODY_BYTES),
    ("POST", r"/api/v2/projects/[^/]+/imports/?", _import_body_limit),
    # Edit operations are small; this holds even if the general limit is raised.
    ("POST", r"/api/v2/projects/[^/]+/npcs/[^/]+/edits/?", 64 * 1024),
)
# Re-validating every NPC of a project happens inside a request, so simulations stay short.
_QUICK_CONFIGURATIONS = 1_000


# --- Storage selection -----------------------------------------------------------------


def create_store(persist: bool) -> DocumentStore:
    """File storage when generations are persisted, otherwise memory (the Cloud Run default)."""
    base = FILE_POLICY if persist else MEMORY_POLICY
    policy = StoragePolicy(
        max_projects=env_int("V2_MAX_PROJECTS", base.max_projects, 1),
        max_npcs_per_project=env_int("V2_MAX_NPCS_PER_PROJECT", base.max_npcs_per_project, 1),
        max_revisions=env_int("V2_MAX_REVISIONS", base.max_revisions, 2),
        max_owner_bytes=env_int("V2_MAX_OWNER_BYTES", base.max_owner_bytes, 1024),
        max_document_bytes=env_int("V2_MAX_DOCUMENT_BYTES", base.max_document_bytes, 1024),
    )
    if persist:
        store = DocumentStore(policy=policy)
        try:
            removed = store.cleanup_orphans()
        except OSError as exc:
            log_failure("v2 storage cleanup failed", exc)
        else:
            if removed:
                logger.warning("Removed %s leftover v2 folder(s) from unfinished work.", removed)
        return store
    backend = MemoryBackend(
        ttl_seconds=env_int("V2_MEMORY_TTL_SECONDS", MEMORY_TTL_SECONDS, 60),
        max_total_bytes=env_int("V2_MEMORY_TOTAL_BYTES", MEMORY_TOTAL_BYTES, 1024),
    )
    return DocumentStore(policy=policy, backend=backend)


def _store(request: Request) -> DocumentStore:
    return request.app.state.v2_store


def _owner(request: Request) -> str:
    owner_id = getattr(request.state, "owner_id", None)
    if not owner_id:
        raise HTTPException(status_code=500, detail="Browser session is unavailable.")
    return owner_id


# --- Errors ----------------------------------------------------------------------------


def _encodable(text: str) -> str:
    """Messages can quote the request, which may hold surrogates a response cannot encode."""
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def _validation_detail(error: ValidationError) -> str:
    return _encodable(
        "; ".join(
            f"{'.'.join(str(part) for part in item['loc']) or 'body'}: {item['msg']}"
            for item in error.errors(include_input=False)[:20]
        )
    )


@contextmanager
def _storage_errors():
    try:
        yield
    except NotFoundError:
        # Also what another session's documents look like.
        raise HTTPException(status_code=404, detail="Not found") from None
    except PreconditionRequiredError as exc:
        raise HTTPException(
            status_code=428,
            detail=f'Send If-Match with the current WorldSpec revision, for example "r1": {exc}.',
        ) from None
    except (AlreadyExistsError, QuotaExceededError) as exc:
        raise HTTPException(status_code=409, detail=_encodable(str(exc))) from None
    except OwnerQuotaError as exc:
        raise HTTPException(status_code=413, detail={"reason": "owner_quota", "message": str(exc)}) from None
    except StorageBusyError as exc:
        raise HTTPException(
            status_code=503, detail=str(exc), headers={"Retry-After": str(CPU_RETRY_AFTER_SECONDS)}
        ) from None
    except DocumentTooLargeError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from None
    except StorageFullError as exc:
        raise HTTPException(
            status_code=503,
            detail=str(exc),
            headers={"Retry-After": str(_STORAGE_FULL_RETRY_AFTER_SECONDS)},
        ) from None
    except RevisionConflictError as exc:
        raise HTTPException(
            status_code=412,
            detail={
                "message": "It changed since the revision you started from. Reload and apply your change again.",
                "latest_revision_id": exc.latest_revision_id,
            },
        ) from None
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=_validation_detail(exc)) from None
    except (ConversionError, InvalidRequestError) as exc:
        raise HTTPException(status_code=422, detail=_encodable(str(exc))) from None
    except (CorruptDocumentError, OSError) as exc:
        log_failure("v2 storage failure", exc)
        raise HTTPException(status_code=500, detail=STORAGE_FAILURE_MESSAGE) from None


# --- Request and response shapes -------------------------------------------------------


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateProjectRequest(_Request):
    name: str = Field(max_length=1000)
    world_spec: dict[str, Any]


class ValidateRequest(_Request):
    world_spec: Any
    npc_document: Any
    max_depth: int | None = Field(default=None, ge=1, le=500)


class BundleNpc(_Request):
    document: dict[str, Any]
    import_losses: list[ImportLoss] = Field(default_factory=list, max_length=10_000)


class ProjectBundle(_Request):
    bundle_type: Literal["npcsim.project"]
    schema_version: Literal["2.0"]
    project_name: str = Field(max_length=1000)
    world_spec: dict[str, Any]
    npcs: list[BundleNpc] = Field(max_length=1000)


class GenerateNpcV2Request(_Request):
    concept: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_CONCEPT_CHARS)]
    # Used as given: no stripping, so that surrounding spaces or line breaks are refused with
    # the rest of ID_PATTERN by the route.
    npc_id: str | None = Field(default=None, max_length=NPC_ID_MAX)
    max_dialogue_depth: int = Field(default=3, ge=1, le=8)
    # Never part of a dump, a job or a log line. Trimmed like the v1 key, so spaces alone are refused.
    client_api_key: Annotated[str, StringConstraints(strip_whitespace=True, min_length=8, max_length=256)] | None = Field(
        default=None, exclude=True
    )


def _json_object(body: Any) -> dict:
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="The request body must be a JSON object.")
    return body


def _project_summary(project: Project) -> dict:
    return {
        "project_id": project.project_id,
        "name": project.name,
        "created_at": project.created_at,
        "world_spec_revision": project.world_spec.revision_id,
    }


def _project_detail(project: Project) -> dict:
    return {**_project_summary(project), "world_spec": project.world_spec.document.model_dump(mode="json")}


def _revision_metadata(revision: Revision) -> dict:
    return {
        "revision_id": revision.revision_id,
        "parent_revision_id": revision.parent_revision_id,
        "reason": revision.reason,
        "created_at": revision.created_at,
    }


def _npc_detail(request: Request, project_id: str, revision: Revision, world_spec: Revision) -> dict:
    """The revision with its report against the current WorldSpec. Reading costs CPU only
    when the report is not cached yet, and only then is it limited."""
    report = _store(request).report_for(
        _owner(request), project_id, revision, world_spec,
        compute_slot=lambda: _cpu_slot(request, "reports"),
    )
    return {
        "npc_id": revision.document.npc_id,
        **_revision_metadata(revision),
        "document": revision.document.model_dump(mode="json"),
        "import_losses": [loss.model_dump(mode="json") for loss in revision.import_losses],
        "validation": report,
    }


def _revalidate(store: DocumentStore, owner: str, project_id: str) -> list[dict]:
    """Check every NPC against the current WorldSpec, after it changed or was restored."""
    world_spec = store.get_world_spec(owner, project_id)
    results = []
    for revision in store.list_npcs(owner, project_id):
        # Restored revisions were validated when written; after a WorldSpec change this is a
        # quick check, and the full report is computed when the NPC is first read.
        report = store.cached_report(owner, project_id, revision, world_spec) or validate_npc(
            revision.document,
            world_spec.document,
            import_losses=revision.import_losses,
            max_configurations=_QUICK_CONFIGURATIONS,
        )
        results.append(
            {
                "npc_id": revision.document.npc_id,
                "revision_id": revision.revision_id,
                "production_readiness": report["production_readiness"],
                "issue_count": report["issue_count"],
                "issues": report["issues"][:20],
                "import_loss_count": len(report["import_losses"]),
            }
        )
    return results


def _if_match(request: Request) -> frozenset[str] | None:
    """The revisions If-Match accepts, or None without the header (RFC 9110 13.1.1).

    The comparison is strong, so a weak tag (W/"r1") matches nothing. "*" accepts any
    existing revision, and a list accepts any of its entries."""
    values = request.headers.getlist("if-match")
    if not any(value.strip() for value in values):
        return None
    accepted = set()
    for item in ",".join(values).split(","):
        tag = item.strip()
        if tag and not tag.startswith("W/"):
            # Unquoted revision ids are accepted for hand-written requests.
            accepted.add(tag[1:-1] if len(tag) >= 2 and tag[0] == tag[-1] == '"' else tag)
    return frozenset(accepted)


def _etag(response: Response, revision_id: str) -> None:
    response.headers["ETag"] = f'"{revision_id}"'


# --- Projects and WorldSpec ------------------------------------------------------------


@router.post("/projects", status_code=201)
def create_project(request: Request, response: Response, body: Any = Body(...)):
    with _storage_errors():
        data = CreateProjectRequest.model_validate(_json_object(body))
        spec_data = {**data.world_spec, "schema_version": "2.0"}
        # A chosen project_id is used as given or refused, never rewritten (design-v2.md 3.1).
        spec_data.setdefault("project_id", f"prj_{uuid4().hex[:16]}")
        spec = WorldSpec.model_validate(spec_data)
        if spec.project_id != spec_data["project_id"]:
            # The model trims strings, which would rename the project the client asked for.
            raise InvalidRequestError("world_spec.project_id must not start or end with spaces or line breaks")
        project = _store(request).create_project(_owner(request), spec, data.name)
    _etag(response, project.world_spec.revision_id)
    return _project_detail(project)


@router.get("/projects")
def list_projects(request: Request):
    with _storage_errors():
        projects = _store(request).list_projects(_owner(request))
    return {"projects": [_project_summary(project) for project in projects]}


@router.get("/projects/{project_id}")
def get_project(project_id: str, request: Request, response: Response):
    with _storage_errors():
        project = _store(request).get_project(_owner(request), project_id)
    _etag(response, project.world_spec.revision_id)
    return _project_detail(project)


def _deleted(revisions: int, **identifiers: str) -> dict:
    return {
        "deleted": {**identifiers, "revisions": revisions},
        "irreversible": True,
        "message": "모든 리비전을 삭제했습니다. 되돌릴 수 없습니다.",
    }


@router.delete("/projects/{project_id}", summary="프로젝트와 모든 NPC 삭제 (되돌릴 수 없음)")
def delete_project(project_id: str, request: Request):
    """되돌릴 수 없습니다. 먼저 GET .../bundle로 번들을 내려받으세요."""
    with _storage_errors():
        revisions = _store(request).delete_project(_owner(request), project_id)
    return _deleted(revisions, project_id=project_id)


@router.put("/projects/{project_id}/world-spec")
def put_world_spec(project_id: str, request: Request, response: Response, body: Any = Body(...)):
    if_match = _if_match(request)
    if if_match is None:
        raise HTTPException(
            status_code=428, detail="Send If-Match with the WorldSpec revision you edited, for example \"r1\"."
        )
    with _storage_errors():
        data = _json_object(body)
        if data.get("project_id", project_id) != project_id:
            raise InvalidRequestError("world_spec.project_id does not match the project")
        spec = WorldSpec.model_validate({**data, "project_id": project_id})
        store, owner = _store(request), _owner(request)
        revision = store.save_world_spec(owner, project_id, spec, if_match, "updated")
        npcs = _revalidate(store, owner, project_id)
    _etag(response, revision.revision_id)
    return {
        **_revision_metadata(revision),
        "world_spec": revision.document.model_dump(mode="json"),
        "npcs": npcs,
    }


# --- NPCs ------------------------------------------------------------------------------


@router.get("/projects/{project_id}/npcs")
def list_npcs(project_id: str, request: Request):
    with _storage_errors():
        store, owner = _store(request), _owner(request)
        revisions = store.list_npcs(owner, project_id)
        world_spec = store.get_world_spec(owner, project_id)
        npcs = []
        for item in revisions:
            # Only a cached report is read: listing never validates. None means not computed
            # yet; reading the NPC computes it.
            report = store.cached_report(owner, project_id, item, world_spec)
            npcs.append(
                {
                    "npc_id": item.document.npc_id,
                    "display_name": item.document.profile.display_name,
                    "revision_id": item.revision_id,
                    "latest_revision_at": item.created_at,
                    "import_loss_count": len(item.import_losses),
                    "readiness": report["production_readiness"] if report else None,
                }
            )
    return {"npcs": npcs}


@router.get("/projects/{project_id}/npcs/{npc_id}")
def get_npc(project_id: str, npc_id: str, request: Request, response: Response):
    with _storage_errors():
        store, owner = _store(request), _owner(request)
        revision = store.get_npc(owner, project_id, npc_id)
        detail = _npc_detail(request, project_id, revision, store.get_world_spec(owner, project_id))
    _etag(response, revision.revision_id)
    return detail


@router.delete("/projects/{project_id}/npcs/{npc_id}", summary="NPC와 모든 리비전 삭제 (되돌릴 수 없음)")
def delete_npc(project_id: str, npc_id: str, request: Request):
    """되돌릴 수 없습니다. 먼저 GET .../bundle로 번들을 내려받으세요."""
    with _storage_errors():
        revisions = _store(request).delete_npc(_owner(request), project_id, npc_id)
    return _deleted(revisions, project_id=project_id, npc_id=npc_id)


@router.get("/projects/{project_id}/npcs/{npc_id}/revisions")
def list_revisions(project_id: str, npc_id: str, request: Request):
    with _storage_errors():
        revisions = _store(request).list_npc_revisions(_owner(request), project_id, npc_id)
    return {"revisions": [_revision_metadata(item) for item in revisions]}


@router.get("/projects/{project_id}/npcs/{npc_id}/revisions/{revision_id}")
def get_revision(project_id: str, npc_id: str, revision_id: str, request: Request):
    with _storage_errors():
        store, owner = _store(request), _owner(request)
        revision = store.get_npc(owner, project_id, npc_id, revision_id)
        return _npc_detail(request, project_id, revision, store.get_world_spec(owner, project_id))


# --- Generation jobs -------------------------------------------------------------------


def _check_new_npc_id(npc_id: str, existing: list[str]) -> None:
    """The rules DocumentStore.create_npc applies, checked before a job takes a slot or the
    model is called: 422 for a bad id (or a case twin), 409 for a taken one."""
    if not re.fullmatch(ID_PATTERN, npc_id):
        raise InvalidRequestError(
            "npc_id may only contain letters, digits and underscores, without spaces or line breaks"
        )
    if is_windows_reserved(npc_id):
        raise InvalidRequestError(f"npc_id '{npc_id}' is a reserved file name on Windows; use another id")
    if npc_id in existing:
        raise AlreadyExistsError(f"NPC '{npc_id}' already exists")
    for other in existing:
        if other.lower() == npc_id.lower():
            raise InvalidRequestError(
                f"npc_id '{npc_id}' differs from '{other}' only in letter case, which Windows "
                "and macOS treat as the same file; use another id"
            )


@router.post("/projects/{project_id}/npcs", status_code=202, summary="Start generating one NPC (async job)")
def generate_npc_job(project_id: str, request: Request, response: Response, body: Any = Body(...)):
    """Answers 202 with a job; poll GET /api/v2/jobs/{job_id}. Shares the generation limits of
    /api/v1 (429 with Retry-After). Everything that can be refused cheaply is refused first."""
    jobs = request.app.state.v2_jobs
    with _storage_errors():
        data = GenerateNpcV2Request.model_validate(_json_object(body))
        if not data.client_api_key and not jobs.has_model_api_key():
            raise HTTPException(
                status_code=503,
                detail="Provide client_api_key or configure GEMINI_API_KEY/GOOGLE_API_KEY before generating NPCs.",
            )
        store, owner = _store(request), _owner(request)
        store.get_project(owner, project_id)  # 404, also for another session's project
        existing = [revision.document.npc_id for revision in store.list_npcs(owner, project_id)]
        if len(existing) >= store.policy.max_npcs_per_project:
            raise QuotaExceededError(
                f"A project holds at most {store.policy.max_npcs_per_project} NPCs. "
                "Delete an NPC from this project or use another project."
            )
        if data.npc_id is not None:
            _check_new_npc_id(data.npc_id, existing)
    job = jobs.submit(
        owner,
        project_id,
        data.concept,
        npc_id=data.npc_id,
        max_dialogue_depth=data.max_dialogue_depth,
        api_key=data.client_api_key,
    )
    if job.get("status") == "REJECTED":
        raise HTTPException(
            status_code=429, detail=job["error"], headers={"Retry-After": str(job.get("retry_after", 2))}
        )
    response.headers["Location"] = f"/api/v2/jobs/{job['job_id']}"
    return job


@router.get("/jobs/{job_id}")
def get_job(job_id: str, request: Request):
    job = request.app.state.v2_jobs.get(job_id, _owner(request))
    if job is None:
        raise HTTPException(status_code=404, detail="Not found")
    return job


# --- Validation, import and bundles ----------------------------------------------------


@router.post("/validate")
def validate(body: Any = Body(...)):
    """Check without storing, for CI and editor plugins."""
    with _storage_errors():
        data = ValidateRequest.model_validate(_json_object(body))
    return validate_npc(data.npc_document, data.world_spec, max_depth=data.max_depth)


def _fit_id(kind: str, identifier: Any, max_length: int, warnings: list[str]) -> Any:
    """Shorten an over-long but otherwise valid id; anything else is left for validation."""
    if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_]+", identifier):
        return identifier
    result = shorten_id(identifier, max_length)
    if result != identifier:
        warnings.append(f"shortened {kind} '{identifier}' to '{result}' (limit {max_length} characters)")
    return result


def _restore_bundle(request: Request, project_id: str, body: dict) -> dict:
    bundle = ProjectBundle.model_validate(body)
    warnings: list[str] = []
    # The bundle goes into the project named in the URL, whichever id it was exported from.
    project_id = _fit_id("project_id", project_id, PROJECT_ID_MAX, warnings)
    spec = WorldSpec.model_validate({**bundle.world_spec, "project_id": project_id})
    documents = []
    for item in bundle.npcs:
        data = dict(item.document)
        if "npc_id" in data:
            data["npc_id"] = _fit_id("npc_id", data["npc_id"], NPC_ID_MAX, warnings)
        documents.append(NpcDocument.model_validate(data))
    losses = {
        document.npc_id: item.import_losses for document, item in zip(documents, bundle.npcs)
    }
    store, owner = _store(request), _owner(request)
    project = store.restore_project(
        owner, spec, bundle.project_name, documents, losses, expected_revision=_if_match(request)
    )
    npcs = _revalidate(store, owner, project_id)
    return {
        "restored": True,
        "project": _project_detail(project),
        "npcs": npcs,
        "failed_npcs": [item["npc_id"] for item in npcs if item["production_readiness"] == "FAILED"],
        "needs_attention_count": sum(item["production_readiness"] != "READY" for item in npcs),
        "warnings": warnings,
    }


def _import_v1(request: Request, project_id: str, body: dict, npc_id: str | None) -> dict:
    store, owner = _store(request), _owner(request)
    project = store.get_project(owner, project_id)
    current = project.world_spec.document
    existing = [revision.document.npc_id for revision in store.list_npcs(owner, project_id)]
    conversion = convert_v1(body, world_spec=current, npc_id=npc_id, existing_npc_ids=existing)
    if find_reference_problems(conversion.document, conversion.world_spec):
        raise HTTPException(
            status_code=422,
            detail={
                "message": "The converted NPC uses names its WorldSpec does not declare. Nothing was saved.",
                "report": conversion.report,
            },
        )
    changed = conversion.world_spec != current
    revision = store.create_npc(
        owner,
        project_id,
        conversion.document,
        reason="v1 import",
        validation=conversion.report,
        world_spec=conversion.world_spec if changed else None,
        base_world_spec_revision=project.world_spec.revision_id if changed else None,
        import_losses=conversion.import_losses,
    )
    return {
        "restored": False,
        "npc_id": revision.document.npc_id,
        **_revision_metadata(revision),
        "validation": conversion.report,
        "world_spec_revision": store.get_project(owner, project_id).world_spec.revision_id,
        "world_spec_changed": changed,
        # Same re-check as PUT world-spec.
        "revalidated": _revalidate(store, owner, project_id) if changed else [],
    }


@router.post("/projects/{project_id}/imports", status_code=201)
def import_into_project(
    project_id: str,
    request: Request,
    body: Any = Body(...),
    npc_id: str | None = Query(default=None, pattern=ID_PATTERN),
):
    """Import a v1 bundle into an existing project, or restore a v2 project bundle."""
    with _storage_errors():
        data = _json_object(body)
        if data.get("bundle_type") == BUNDLE_TYPE:
            if not re.fullmatch(ID_PATTERN, project_id):
                raise NotFoundError("not found")
            return _restore_bundle(request, project_id, data)
        return _import_v1(request, project_id, data, npc_id)


@router.get("/projects/{project_id}/bundle")
def download_bundle(project_id: str, request: Request):
    """The WorldSpec and each NPC's latest revision, which the imports route can restore."""
    with _storage_errors():
        project, revisions = _store(request).export_project(_owner(request), project_id)
    bundle = {
        "bundle_type": BUNDLE_TYPE,
        "schema_version": "2.0",
        "project_name": project.name,
        "world_spec": project.world_spec.document.model_dump(mode="json"),
        "npcs": [
            {
                "document": item.document.model_dump(mode="json"),
                "import_losses": [loss.model_dump(mode="json") for loss in item.import_losses],
            }
            for item in revisions
        ],
    }
    content = json.dumps(bundle, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    # The project was found, so its id has passed the id pattern and is safe in a header.
    return Response(
        content=content,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{project.project_id}.npcsim.json"'},
    )


# --- Unity export ----------------------------------------------------------------------


@router.get("/projects/{project_id}/exports/unity.zip", summary="Unity export zip")
def export_unity(
    project_id: str, request: Request, include_runtime: bool = False, include_failed: bool = False
):
    """Unpack into the Unity project root. FAILED NPCs are left out unless include_failed."""
    runtime_directory = None
    if include_runtime:
        runtime_directory = Path(os.getenv("NPCSIM_RUNTIME_PACKAGE_DIR", "").strip() or DEFAULT_RUNTIME_DIRECTORY)
    with _storage_errors():
        store, owner = _store(request), _owner(request)
        project, revisions = store.export_project(owner, project_id)
        # Creating and restoring refuse these ids; this is for data stored before they did.
        twins = store.case_variants(owner, project_id)
        try:
            export = build_unity_export(
                project,
                revisions,
                generated_at=datetime.now(UTC),
                include_failed=include_failed,
                runtime_directory=runtime_directory,
                other_project_ids=twins,
            )
        except ExportNameError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        except RuntimePackageError as exc:
            log_failure("v2 runtime package is unavailable", exc)
            raise HTTPException(
                status_code=501,
                detail="This server cannot bundle the runtime package. Export without include_runtime "
                "and install it from the git URL.",
            ) from None
    return Response(
        content=export.content,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{export.file_name}"'},
    )
