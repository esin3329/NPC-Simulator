"""Projects, WorldSpecs and NPC revisions, stored as files under one directory per owner.

Layout (directory names are derived from ids, see _safe_name):

    {root}/{owner}/projects/{project}/world-spec/r1.json, r2.json, ...
    {root}/{owner}/projects/{project}/npcs/{npc}/r1.json, r2.json, ...

Every revision is a full snapshot in its own file, written atomically and never changed. The
latest revision is the highest number, so no separate pointer can fall out of step: a
project or NPC exists exactly when its r1.json does.

Every method takes the owner id and only ever looks inside that owner's directory, so
another owner's document is reported as not found.

Like v1's job files, this assumes a single server process (phase 1: one instance). The lock
below does not coordinate separate processes.
"""

import hashlib
import json
import logging
import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from npcdoc.models import ID_PATTERN, NpcDocument, WorldSpec, parse_npc_document


logger = logging.getLogger("npc_simulator")

DEFAULT_ROOT = Path(__file__).resolve().parent.parent / "outputs" / "v2"
MAX_NAME_LENGTH = 200
MAX_REASON_LENGTH = 500
_PLAIN_NAME_LENGTH = 40
_REVISION_FILE_RE = re.compile(r"r([1-9][0-9]{0,8})\.json")

# Shared by all stores, so two instances on the same directory still take turns.
_write_lock = threading.RLock()


class StorageError(Exception):
    pass


class NotFoundError(StorageError):
    """Missing, or owned by someone else. Callers cannot tell the two apart."""


class AlreadyExistsError(StorageError):
    pass


class RevisionConflictError(StorageError):
    """The change was based on an older revision (the HTTP If-Match check)."""

    def __init__(self, latest_revision_id: str) -> None:
        super().__init__(f"the latest revision is {latest_revision_id}")
        self.latest_revision_id = latest_revision_id


class CorruptDocumentError(StorageError):
    pass


@dataclass(frozen=True)
class Revision:
    revision_id: str
    parent_revision_id: str | None
    reason: str
    created_at: str
    document: Any  # WorldSpec or NpcDocument
    validation: dict | None = None


@dataclass(frozen=True)
class Project:
    project_id: str
    name: str
    created_at: str
    world_spec: Revision


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _owner_name(owner_id: str) -> str:
    # A missing owner must never fall back to a shared or unfiltered view.
    if not isinstance(owner_id, str) or not owner_id:
        raise ValueError("owner_id is required")
    return _hash(owner_id)[:32]


def _safe_name(identifier: str) -> str:
    """A directory name for a project or NPC id.

    Ids are case-sensitive but Windows and macOS file names usually are not, some valid ids
    ("con", "nul") are reserved on Windows, and two 128-character ids would exceed its path
    limit. So the name is always lowercase, prefixed and short; ids that cannot be used as
    they are get a hash. The "i-" and "h-" prefixes keep the two forms apart."""
    if not isinstance(identifier, str) or not re.fullmatch(ID_PATTERN, identifier):
        raise NotFoundError("not found")
    if identifier == identifier.lower() and len(identifier) <= _PLAIN_NAME_LENGTH:
        return f"i-{identifier}"
    return f"h-{identifier.lower()[:24]}-{_hash(identifier)[:20]}"


def _revision_numbers(directory: Path) -> list[int]:
    try:
        names = os.listdir(directory)
    except (FileNotFoundError, NotADirectoryError):
        return []
    return sorted(int(match.group(1)) for name in names if (match := _REVISION_FILE_RE.fullmatch(name)))


def _check_text(value: str, what: str, maximum: int, required: bool) -> str:
    text = value.strip() if isinstance(value, str) else None
    if text is None or len(text) > maximum or (required and not text):
        raise ValueError(f"{what} must be {'1 to' if required else 'at most'} {maximum} characters")
    return text


class DocumentStore:
    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root) if root is not None else DEFAULT_ROOT

    # --- paths and files ---------------------------------------------------------------

    def _projects_dir(self, owner_id: str) -> Path:
        return self.root / _owner_name(owner_id) / "projects"

    def _project_dir(self, owner_id: str, project_id: str) -> Path:
        return self._projects_dir(owner_id) / _safe_name(project_id)

    def _spec_dir(self, owner_id: str, project_id: str) -> Path:
        return self._project_dir(owner_id, project_id) / "world-spec"

    def _npc_dir(self, owner_id: str, project_id: str, npc_id: str) -> Path:
        return self._project_dir(owner_id, project_id) / "npcs" / _safe_name(npc_id)

    @staticmethod
    def _read_record(directory: Path, number: int) -> dict:
        path = directory / f"r{number}.json"
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise NotFoundError("not found") from None
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
            raise CorruptDocumentError(f"cannot read revision r{number}") from exc
        if not isinstance(record, dict) or record.get("revision_id") != f"r{number}":
            raise CorruptDocumentError(f"revision r{number} has an unexpected format")
        return record

    def _read_revision(
        self, directory: Path, number: int, model: type, belongs: Callable[[Any], bool]
    ) -> tuple[Revision, dict]:
        record = self._read_record(directory, number)
        try:
            # No WorldSpec context here: an old revision stays readable after the spec changes.
            revision = Revision(
                revision_id=record["revision_id"],
                parent_revision_id=record["parent_revision_id"],
                reason=record["reason"],
                created_at=record["created_at"],
                document=model.model_validate(record["document"]),
                validation=record.get("validation"),
            )
        except (KeyError, ValidationError) as exc:
            raise CorruptDocumentError(f"revision r{number} has invalid content") from exc
        if not belongs(revision.document):
            raise CorruptDocumentError(f"revision r{number} belongs to a different id")
        return revision, record

    def _read_selected(
        self, directory: Path, revision_id: str | None, model: type, belongs: Callable[[Any], bool]
    ) -> tuple[Revision, dict]:
        numbers = _revision_numbers(directory)
        if revision_id is None:
            if not numbers:
                raise NotFoundError("not found")
            # A damaged latest revision is an error, never a silent step back to an older one.
            number = numbers[-1]
        else:
            match = _REVISION_FILE_RE.fullmatch(f"{revision_id}.json")
            if not match or int(match.group(1)) not in numbers:
                raise NotFoundError("not found")
            number = int(match.group(1))
        return self._read_revision(directory, number, model, belongs)

    @staticmethod
    def _write_revision(
        directory: Path,
        number: int,
        document: Any,
        reason: str,
        validation: dict | None,
        extra: dict | None = None,
    ) -> Revision:
        """Create r{number}.json atomically. The caller holds the write lock."""
        revision = Revision(
            revision_id=f"r{number}",
            parent_revision_id=f"r{number - 1}" if number > 1 else None,
            reason=reason,
            created_at=datetime.now(UTC).isoformat(),
            document=document,
            validation=validation,
        )
        record = {
            "revision_id": revision.revision_id,
            "parent_revision_id": revision.parent_revision_id,
            "reason": revision.reason,
            "created_at": revision.created_at,
            "document": document.model_dump(mode="json"),
            "validation": validation,
            **(extra or {}),
        }
        # Serialize before touching the disk, so bad content leaves nothing behind.
        content = json.dumps(record, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
        target = directory / f"r{number}.json"
        temporary = directory / f".{uuid4().hex[:12]}.tmp"
        directory.mkdir(parents=True, exist_ok=True)
        try:
            with open(temporary, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            if target.exists():
                raise RevisionConflictError(revision.revision_id)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        return revision

    # --- projects and world specs ------------------------------------------------------

    def create_project(self, owner_id: str, world_spec: WorldSpec, name: str) -> Project:
        name = _check_text(name, "name", MAX_NAME_LENGTH, required=True)
        spec = WorldSpec.model_validate(world_spec.model_dump())
        directory = self._spec_dir(owner_id, spec.project_id)
        with _write_lock:
            if _revision_numbers(directory):
                raise AlreadyExistsError(f"project '{spec.project_id}' already exists")
            revision = self._write_revision(directory, 1, spec, "created", None, {"project_name": name})
        return Project(spec.project_id, name, revision.created_at, revision)

    def get_project(self, owner_id: str, project_id: str) -> Project:
        directory = self._spec_dir(owner_id, project_id)

        def belongs(spec: WorldSpec) -> bool:
            return spec.project_id == project_id

        latest, record = self._read_selected(directory, None, WorldSpec, belongs)
        first, _ = self._read_selected(directory, "r1", WorldSpec, belongs)
        name = record.get("project_name")
        if not isinstance(name, str):
            raise CorruptDocumentError("the project name is missing")
        return Project(project_id, name, first.created_at, latest)

    def list_projects(self, owner_id: str) -> list[Project]:
        projects = []
        for directory in sorted(self._projects_dir(owner_id).glob("*")):
            numbers = _revision_numbers(directory / "world-spec")
            if not numbers:
                continue
            try:
                record = self._read_record(directory / "world-spec", numbers[-1])
                document = record.get("document")
                project_id = document.get("project_id") if isinstance(document, dict) else None
                projects.append(self.get_project(owner_id, project_id))
            except StorageError:
                logger.warning("Skipping an unreadable project in %s", directory.name)
        return sorted(projects, key=lambda project: (project.created_at, project.project_id))

    def get_world_spec(self, owner_id: str, project_id: str, revision_id: str | None = None) -> Revision:
        revision, _ = self._read_selected(
            self._spec_dir(owner_id, project_id),
            revision_id,
            WorldSpec,
            lambda spec: spec.project_id == project_id,
        )
        return revision

    def save_world_spec(
        self, owner_id: str, project_id: str, world_spec: WorldSpec, base_revision: str, reason: str
    ) -> Revision:
        """Add a WorldSpec revision. Existing NPCs are not changed or re-validated here."""
        reason = _check_text(reason, "reason", MAX_REASON_LENGTH, required=False)
        spec = WorldSpec.model_validate(world_spec.model_dump())
        if spec.project_id != project_id:
            raise ValueError("world_spec.project_id does not match the project")
        with _write_lock:
            project = self.get_project(owner_id, project_id)
            latest = project.world_spec.revision_id
            if base_revision != latest:
                raise RevisionConflictError(latest)
            return self._write_revision(
                self._spec_dir(owner_id, project_id),
                int(latest[1:]) + 1,
                spec,
                reason,
                None,
                {"project_name": project.name},
            )

    # --- NPC revisions -----------------------------------------------------------------

    def _checked_npc(self, owner_id: str, project_id: str, document: NpcDocument) -> NpcDocument:
        """Reject references the project's current WorldSpec does not allow. Broken links are
        allowed (design-v2.md 1.3.1). Raises pydantic.ValidationError."""
        spec = self.get_world_spec(owner_id, project_id).document
        return parse_npc_document(document.model_dump(), spec)

    def create_npc(
        self,
        owner_id: str,
        project_id: str,
        document: NpcDocument,
        reason: str = "created",
        validation: dict | None = None,
    ) -> Revision:
        reason = _check_text(reason, "reason", MAX_REASON_LENGTH, required=False)
        with _write_lock:
            checked = self._checked_npc(owner_id, project_id, document)
            directory = self._npc_dir(owner_id, project_id, checked.npc_id)
            if _revision_numbers(directory):
                raise AlreadyExistsError(f"NPC '{checked.npc_id}' already exists")
            return self._write_revision(directory, 1, checked, reason, validation)

    def save_npc(
        self,
        owner_id: str,
        project_id: str,
        document: NpcDocument,
        base_revision: str,
        reason: str,
        validation: dict | None = None,
    ) -> Revision:
        """Add a revision on top of `base_revision`, which must still be the latest."""
        reason = _check_text(reason, "reason", MAX_REASON_LENGTH, required=False)
        with _write_lock:
            checked = self._checked_npc(owner_id, project_id, document)
            latest = self.get_npc(owner_id, project_id, checked.npc_id)
            if base_revision != latest.revision_id:
                raise RevisionConflictError(latest.revision_id)
            return self._write_revision(
                self._npc_dir(owner_id, project_id, checked.npc_id),
                int(latest.revision_id[1:]) + 1,
                checked,
                reason,
                validation,
            )

    def get_npc(
        self, owner_id: str, project_id: str, npc_id: str, revision_id: str | None = None
    ) -> Revision:
        revision, _ = self._read_selected(
            self._npc_dir(owner_id, project_id, npc_id),
            revision_id,
            NpcDocument,
            lambda document: document.npc_id == npc_id,
        )
        return revision

    def list_npc_revisions(self, owner_id: str, project_id: str, npc_id: str) -> list[Revision]:
        """All revisions, oldest first."""
        numbers = _revision_numbers(self._npc_dir(owner_id, project_id, npc_id))
        if not numbers:
            raise NotFoundError("not found")
        return [self.get_npc(owner_id, project_id, npc_id, f"r{number}") for number in numbers]

    def list_npcs(self, owner_id: str, project_id: str) -> list[Revision]:
        """The latest revision of each NPC in the project, ordered by npc_id."""
        self.get_project(owner_id, project_id)
        latest = []
        for directory in sorted((self._project_dir(owner_id, project_id) / "npcs").glob("*")):
            numbers = _revision_numbers(directory)
            if not numbers:
                continue
            try:
                record = self._read_record(directory, numbers[-1])
                document = record.get("document")
                npc_id = document.get("npc_id") if isinstance(document, dict) else None
                latest.append(self.get_npc(owner_id, project_id, npc_id))
            except StorageError:
                logger.warning("Skipping an unreadable NPC in %s", directory.name)
        return sorted(latest, key=lambda revision: revision.document.npc_id)
