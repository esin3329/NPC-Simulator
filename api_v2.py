"""/api/v2: projects, NPC documents, validation, import and project bundles (design-v2.md 2.5).

Every route is scoped to the signed browser session. Generation, jobs and Unity export are not
here yet (design tasks T2, T6 and T9).
"""

import json
import logging
import os
import re
import traceback
from contextlib import contextmanager
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Body, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect

from npcdoc.convert_v1 import ConversionError, convert_v1
from npcdoc.losses import ImportLoss
from npcdoc.models import ID_PATTERN, NpcDocument, WorldSpec, find_reference_problems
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
    Project,
    QuotaExceededError,
    Revision,
    RevisionConflictError,
    StorageFullError,
    StoragePolicy,
)
from validation import validate_npc


logger = logging.getLogger("npc_simulator")

UNEXPECTED_ERROR_MESSAGE = "Unexpected server error."
STORAGE_FAILURE_MESSAGE = "Stored data could not be read or written."
_SECRET_ENV_NAMES = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "SESSION_SECRET")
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


async def _cached_json(request: Request) -> Any:
    try:
        return await request.json()
    except Exception:
        return None


class V2Route(APIRoute):
    """Every v2 route answers an unexpected error with a fixed 500 message."""

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def guarded(request: Request) -> Response:
            try:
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
IMPORT_BODY_BYTES = 10 * _MB
LARGE_BODY_BYTES = 2 * _MB
# (method, path pattern, limit). Other requests keep MAX_REQUEST_BODY_BYTES.
BODY_LIMITS = (
    ("POST", r"/api/v2/validate/?", LARGE_BODY_BYTES),
    ("PUT", r"/api/v2/projects/[^/]+/world-spec/?", LARGE_BODY_BYTES),
    ("POST", r"/api/v2/projects/[^/]+/imports/?", IMPORT_BODY_BYTES),
    # Edit operations are small; this holds even if the general limit is raised.
    ("POST", r"/api/v2/projects/[^/]+/npcs/[^/]+/edits/?", 64 * 1024),
)
# Re-validating every NPC of a project happens inside a request, so simulations stay short.
_QUICK_CONFIGURATIONS = 1_000


# --- Storage selection -----------------------------------------------------------------


def _env_int(name: str, default: int, minimum: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        logger.warning("Ignoring invalid %s; using %s.", name, default)
        return default


def create_store(persist: bool) -> DocumentStore:
    """File storage when generations are persisted, otherwise memory (the Cloud Run default)."""
    base = FILE_POLICY if persist else MEMORY_POLICY
    policy = StoragePolicy(
        max_projects=_env_int("V2_MAX_PROJECTS", base.max_projects, 1),
        max_npcs_per_project=_env_int("V2_MAX_NPCS_PER_PROJECT", base.max_npcs_per_project, 1),
        max_revisions=_env_int("V2_MAX_REVISIONS", base.max_revisions, 2),
        max_owner_bytes=_env_int("V2_MAX_OWNER_BYTES", base.max_owner_bytes, 1024),
        max_document_bytes=_env_int("V2_MAX_DOCUMENT_BYTES", base.max_document_bytes, 1024),
    )
    if persist:
        return DocumentStore(policy=policy)
    backend = MemoryBackend(
        ttl_seconds=_env_int("V2_MEMORY_TTL_SECONDS", MEMORY_TTL_SECONDS, 60),
        max_total_bytes=_env_int("V2_MEMORY_TOTAL_BYTES", MEMORY_TOTAL_BYTES, 1024),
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
    except (AlreadyExistsError, QuotaExceededError) as exc:
        raise HTTPException(status_code=409, detail=_encodable(str(exc))) from None
    except DocumentTooLargeError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from None
    except StorageFullError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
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


def _report(revision: Revision, world_spec: WorldSpec, **limits) -> dict:
    """The report against the current WorldSpec, with the revision's unresolved import losses."""
    return validate_npc(revision.document, world_spec, import_losses=revision.import_losses, **limits)


def _npc_detail(revision: Revision, world_spec: WorldSpec) -> dict:
    return {
        "npc_id": revision.document.npc_id,
        **_revision_metadata(revision),
        "document": revision.document.model_dump(mode="json"),
        "import_losses": [loss.model_dump(mode="json") for loss in revision.import_losses],
        "validation": _report(revision, world_spec),
    }


def _revalidate(store: DocumentStore, owner: str, project_id: str) -> list[dict]:
    """Check every NPC against the current WorldSpec, after it changed."""
    world_spec = store.get_world_spec(owner, project_id).document
    results = []
    for revision in store.list_npcs(owner, project_id):
        report = _report(revision, world_spec, max_configurations=_QUICK_CONFIGURATIONS)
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


def _etag(response: Response, revision_id: str) -> None:
    response.headers["ETag"] = f'"{revision_id}"'


# --- Projects and WorldSpec ------------------------------------------------------------


@router.post("/projects", status_code=201)
def create_project(request: Request, response: Response, body: Any = Body(...)):
    with _storage_errors():
        data = CreateProjectRequest.model_validate(_json_object(body))
        # The server names projects; the other fields come from the client.
        spec = WorldSpec.model_validate(
            {**data.world_spec, "schema_version": "2.0", "project_id": f"prj_{uuid4().hex[:16]}"}
        )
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


@router.delete("/projects/{project_id}", status_code=204)
def delete_project(project_id: str, request: Request):
    with _storage_errors():
        _store(request).delete_project(_owner(request), project_id)


@router.put("/projects/{project_id}/world-spec")
def put_world_spec(project_id: str, request: Request, response: Response, body: Any = Body(...)):
    if_match = request.headers.get("if-match", "").strip().removeprefix("W/").strip('"')
    if not if_match:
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
        revisions = _store(request).list_npcs(_owner(request), project_id)
    return {
        "npcs": [
            {
                "npc_id": item.document.npc_id,
                "display_name": item.document.profile.display_name,
                "revision_id": item.revision_id,
                "updated_at": item.created_at,
                "import_loss_count": len(item.import_losses),
            }
            for item in revisions
        ]
    }


@router.get("/projects/{project_id}/npcs/{npc_id}")
def get_npc(project_id: str, npc_id: str, request: Request, response: Response):
    with _storage_errors():
        store, owner = _store(request), _owner(request)
        revision = store.get_npc(owner, project_id, npc_id)
        world_spec = store.get_world_spec(owner, project_id).document
    _etag(response, revision.revision_id)
    return _npc_detail(revision, world_spec)


@router.delete("/projects/{project_id}/npcs/{npc_id}", status_code=204)
def delete_npc(project_id: str, npc_id: str, request: Request):
    with _storage_errors():
        _store(request).delete_npc(_owner(request), project_id, npc_id)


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
        world_spec = store.get_world_spec(owner, project_id).document
    return _npc_detail(revision, world_spec)


# --- Validation, import and bundles ----------------------------------------------------


@router.post("/validate")
def validate(body: Any = Body(...)):
    """Check without storing, for CI and editor plugins."""
    with _storage_errors():
        data = ValidateRequest.model_validate(_json_object(body))
    return validate_npc(data.npc_document, data.world_spec, max_depth=data.max_depth)


def _restore_bundle(request: Request, project_id: str, body: dict) -> dict:
    bundle = ProjectBundle.model_validate(body)
    # The bundle goes into the project named in the URL, whichever id it was exported from.
    spec = WorldSpec.model_validate({**bundle.world_spec, "project_id": project_id})
    documents = [NpcDocument.model_validate(item.document) for item in bundle.npcs]
    losses = {
        document.npc_id: item.import_losses for document, item in zip(documents, bundle.npcs)
    }
    store, owner = _store(request), _owner(request)
    project = store.restore_project(owner, spec, bundle.project_name, documents, losses)
    return {
        "restored": True,
        "project": _project_detail(project),
        "npcs": _revalidate(store, owner, project_id),
    }


def _import_v1(request: Request, project_id: str, body: dict, npc_id: str | None) -> dict:
    store, owner = _store(request), _owner(request)
    project = store.get_project(owner, project_id)
    current = project.world_spec.document
    conversion = convert_v1(body, world_spec=current, npc_id=npc_id)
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
