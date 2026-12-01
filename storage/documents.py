"""Projects, WorldSpecs and NPC revisions, kept apart per owner.

Layout, in files or in memory (names are derived from ids, see _safe_name):

    {owner}/projects/{project}/world-spec/r1.json, r2.json, ...
    {owner}/projects/{project}/npcs/{npc}/r1.json, r2.json, ...

Every revision is a full snapshot, written atomically and never changed. The latest revision
is the highest number, so no separate pointer can fall out of step: a project or NPC exists
exactly when its r1.json does. When there are more revisions than the policy keeps, the
oldest ones are removed, but never the first or the latest; a parent_revision_id can then
name a revision that is gone.

Every method takes the owner id and only ever looks inside that owner's directory, so
another owner's document is reported as not found.

Like v1's job files, this assumes a single server process (phase 1: one instance). The lock
below does not coordinate separate processes, and memory storage is not shared between them.
"""

import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from npcdoc.ids import assign_loc_keys, is_windows_reserved
from npcdoc.losses import ImportLoss, unresolved_losses
from npcdoc.models import ID_PATTERN, NpcDocument, WorldSpec, parse_npc_document
from validation import report as validation_report


logger = logging.getLogger("npc_simulator")

DEFAULT_ROOT = Path(__file__).resolve().parent.parent / "outputs" / "v2"
MAX_NAME_LENGTH = 200
MAX_REASON_LENGTH = 500
_PLAIN_NAME_LENGTH = 40
_OWNER_DIR_RE = re.compile(r"[0-9a-f]{32}")
_PROJECT_DIR_RE = re.compile(r"[ih]-[a-z0-9_-]+")
_REVISION_FILE_RE = re.compile(r"r([1-9][0-9]{0,8})\.json")
_REPORT_FILE_RE = re.compile(r"r([1-9][0-9]{0,8})\.report\.json")
# In a project folder while a restore writes into an existing project (FileBackend).
_RESTORE_MARKER = ".restore-pending"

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


class PreconditionRequiredError(StorageError):
    """Overwriting needs the revision the caller expects to replace (the HTTP If-Match header)."""


class CorruptDocumentError(StorageError):
    pass


class InvalidRequestError(StorageError, ValueError):
    """The caller's data is not acceptable. The message is safe to show them; other
    ValueErrors are bugs and must not reach clients."""


class QuotaExceededError(StorageError):
    """A count limit was reached. The message says what to delete."""


class DocumentTooLargeError(StorageError):
    """A size limit was exceeded. The message says what to do."""


class OwnerQuotaError(DocumentTooLargeError):
    """The owner's stored total would be exceeded. It is not about the size of one request."""


class StorageBusyError(StorageError):
    """The files are in use for a moment; the same request can be retried."""


class StorageFullError(StorageError):
    """The server as a whole has no room left (memory storage)."""


@dataclass(frozen=True)
class StoragePolicy:
    max_projects: int
    max_npcs_per_project: int
    # Per NPC, and per project's WorldSpec. At least 2: the first and the latest are kept.
    max_revisions: int
    max_owner_bytes: int
    max_document_bytes: int


_MB = 1024 * 1024
# design-v2.md 2.5, "T8 storage policy".
FILE_POLICY = StoragePolicy(20, 100, 50, 50 * _MB, 2 * _MB)
MEMORY_POLICY = StoragePolicy(5, 20, 10, 10 * _MB, 2 * _MB)
MEMORY_TTL_SECONDS = 24 * 60 * 60
# Anonymous sessions are free to create, so per-owner limits alone cannot bound memory.
MEMORY_TOTAL_BYTES = 256 * _MB

Key = tuple[str, ...]
# The revision a caller expects to replace: one id, any of several, or "*" for "whatever
# exists". An empty set matches nothing.
Expected = str | set[str] | frozenset[str]


def _matches(expected: Expected, latest: str) -> bool:
    accepted = {expected} if isinstance(expected, str) else set(expected)
    return latest in accepted or "*" in accepted


@dataclass(frozen=True)
class Revision:
    revision_id: str
    parent_revision_id: str | None
    reason: str
    created_at: str
    document: Any  # WorldSpec or NpcDocument
    validation: dict | None = None
    # Conditions an import dropped that are still unresolved in this revision.
    import_losses: list[ImportLoss] = field(default_factory=list)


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


def _numbers_in(names) -> list[int]:
    return sorted(int(match.group(1)) for name in names if (match := _REVISION_FILE_RE.fullmatch(name)))


class FileBackend:
    """Revisions as files under `root`."""

    mode = "file"

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _path(self, key: Key) -> Path:
        return self.root.joinpath(*key)

    def touch(self, owner: str, writing: bool) -> None:
        pass

    def numbers(self, key: Key) -> list[int]:
        try:
            return _numbers_in(os.listdir(self._path(key)))
        except (FileNotFoundError, NotADirectoryError):
            return []

    def read(self, key: Key, number: int) -> bytes:
        return (self._path(key) / f"r{number}.json").read_bytes()

    def create(self, key: Key, number: int, content: bytes) -> None:
        """Create r{number}.json atomically; raises FileExistsError if it is there."""
        directory = self._path(key)
        target = directory / f"r{number}.json"
        temporary = directory / f".{uuid4().hex[:12]}.tmp"
        directory.mkdir(parents=True, exist_ok=True)
        try:
            with open(temporary, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            if target.exists():
                raise FileExistsError(target.name)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)

    def size(self, key: Key, number: int) -> int:
        try:
            return (self._path(key) / f"r{number}.json").stat().st_size
        except FileNotFoundError:
            return 0

    def remove(self, key: Key, number: int) -> None:
        (self._path(key) / f"r{number}.json").unlink(missing_ok=True)
        (self._path(key) / f"r{number}.report.json").unlink(missing_ok=True)

    def read_report(self, key: Key, number: int) -> bytes | None:
        try:
            return (self._path(key) / f"r{number}.report.json").read_bytes()
        except OSError:
            return None

    def write_report(self, key: Key, number: int, content: bytes) -> None:
        """Replace the cached report. Failing is harmless: it is computed again later."""
        directory = self._path(key)
        temporary = directory / f".{uuid4().hex[:12]}.tmp"
        try:
            temporary.write_bytes(content)
            os.replace(temporary, directory / f"r{number}.report.json")
        except OSError:
            logger.warning("Could not cache a validation report")
        finally:
            temporary.unlink(missing_ok=True)

    def _report_files(self, key: Key):
        for directory, subdirectories, names in os.walk(self._path(key)):
            subdirectories[:] = [name for name in subdirectories if not name.startswith(".")]
            yield from (Path(directory) / name for name in names if _REPORT_FILE_RE.fullmatch(name))

    def report_usage(self, key: Key) -> int:
        total = 0
        for path in self._report_files(key):
            try:
                total += path.stat().st_size
            except FileNotFoundError:
                pass
        return total

    def drop_reports(self, key: Key) -> None:
        for path in list(self._report_files(key)):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.warning("Could not remove a cached validation report")

    def children(self, key: Key) -> list[str]:
        try:
            return sorted(name for name in os.listdir(self._path(key)) if not name.startswith("."))
        except (FileNotFoundError, NotADirectoryError):
            return []

    def usage(self, key: Key) -> int:
        total = 0
        for directory, subdirectories, names in os.walk(self._path(key)):
            subdirectories[:] = [name for name in subdirectories if not name.startswith(".")]
            for name in names:
                if _REVISION_FILE_RE.fullmatch(name):
                    try:
                        total += os.path.getsize(os.path.join(directory, name))
                    except FileNotFoundError:
                        pass
        return total

    def delete_tree(self, key: Key) -> None:
        directory = self._path(key)
        if not directory.exists():
            return
        # Renaming hides everything at once; a half-finished delete is never visible.
        trash = directory.with_name(f".deleted-{uuid4().hex[:12]}")
        try:
            os.replace(directory, trash)
        except PermissionError as exc:
            # Windows refuses while something (an editor, a virus scanner) has a file open.
            raise StorageBusyError("The files are in use. Nothing was deleted; retry in a moment.") from exc
        shutil.rmtree(trash, ignore_errors=True)

    def begin_restore(self, project: Key, world_spec_number: int, npcs: dict[str, bytes]) -> None:
        """Before a restore writes into an existing project, note which NPC folders it
        creates, what goes into each, and the WorldSpec revision it writes last."""
        directory = self._path(project)
        marker = {
            "world_spec_revision": world_spec_number,
            "npcs": {name: hashlib.sha256(content).hexdigest() for name, content in npcs.items()},
        }
        temporary = directory / f".{uuid4().hex[:12]}.tmp"
        try:
            with open(temporary, "wb") as handle:
                handle.write(json.dumps(marker).encode("ascii"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, directory / _RESTORE_MARKER)
        finally:
            temporary.unlink(missing_ok=True)

    def finish_restore(self, project: Key) -> int:
        """Settle what begin_restore noted. If that WorldSpec revision or a newer one is
        there, everything stays. Otherwise the restore stopped part way, and the NPCs it
        wrote are removed, but only those still exactly as it wrote them: nothing made or
        edited since is ever removed. Returns how many NPC folders were removed."""
        marker = self._path(project) / _RESTORE_MARKER
        try:
            noted = json.loads(marker.read_bytes())
            number, npcs = int(noted["world_spec_revision"]), dict(noted["npcs"])
        except FileNotFoundError:
            return 0
        except (OSError, ValueError, KeyError, TypeError):
            logger.warning("Ignoring an unreadable restore marker in %s", project[-1])
            return 0
        removed = 0
        written = self.numbers((*project, "world-spec"))
        if not written:
            return 0  # not a project: cleanup_orphans removes the whole folder
        if written[-1] < number:
            for name, digest in npcs.items():
                key = (*project, "npcs", name)
                if _PROJECT_DIR_RE.fullmatch(name) and self.numbers(key) == [1]:
                    if hashlib.sha256(self.read(key, 1)).hexdigest() == digest:
                        # If this fails, the marker stays and the next attempt goes on.
                        self.delete_tree(key)
                        removed += 1
        try:
            marker.unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not remove a restore marker in %s", project[-1])
        return removed

    def cleanup_orphans(self) -> int:
        """Remove what an interrupted process left behind: projects without any WorldSpec
        revision (it is written last), NPCs of a restore that stopped before writing its
        WorldSpec, and half-finished deletes. Only directories named the way this store
        names them are touched. Returns how many were removed."""
        removed = 0
        for owner in self.children(()):
            if not _OWNER_DIR_RE.fullmatch(owner):
                continue
            projects = self._path((owner, "projects"))
            try:
                names = os.listdir(projects)
            except OSError:
                continue
            for name in names:
                try:
                    if name.startswith(".deleted-"):
                        shutil.rmtree(projects / name)
                    elif _PROJECT_DIR_RE.fullmatch(name) and (projects / name).is_dir():
                        # An unreadable directory raises here and is left alone.
                        if self.numbers((owner, "projects", name, "world-spec")):
                            removed += self.finish_restore((owner, "projects", name))
                            continue
                        shutil.rmtree(projects / name)
                    else:
                        continue
                    removed += 1
                except (OSError, StorageError):
                    logger.warning("Could not clean up %s", name)
        return removed

    def check_room(self, added_bytes: int) -> None:
        pass


class MemoryBackend:

    """Revisions kept in this process only. An owner's data is deleted when the owner has
    not used it for `ttl_seconds`."""

    mode = "memory"
    _SWEEP_SECONDS = 60

    def __init__(
        self,
        ttl_seconds: float = MEMORY_TTL_SECONDS,
        max_total_bytes: int = MEMORY_TOTAL_BYTES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_total_bytes = max_total_bytes
        self._clock = clock
        self._lock = threading.RLock()
        self._owners: dict[str, dict[Key, dict[int, bytes]]] = {}
        # Cached validation reports, also counted in _total.
        self._reports: dict[str, dict[tuple[Key, int], bytes]] = {}
        self._last_access: dict[str, float] = {}
        self._total = 0
        self._next_sweep = 0.0

    def _drop_owner(self, owner: str) -> None:
        for content in self._reports.pop(owner, {}).values():
            self._total -= len(content)
        for revisions in self._owners.pop(owner, {}).values():
            self._total -= sum(len(content) for content in revisions.values())
        self._last_access.pop(owner, None)

    def purge_expired(self) -> None:
        with self._lock:
            now = self._clock()
            for owner, seen in list(self._last_access.items()):
                if now - seen >= self.ttl_seconds:
                    self._drop_owner(owner)
            self._next_sweep = now + self._SWEEP_SECONDS

    def touch(self, owner: str, writing: bool) -> None:
        """Called once at the start of each store operation."""
        with self._lock:
            now = self._clock()
            seen = self._last_access.get(owner)
            if seen is not None and now - seen >= self.ttl_seconds:
                self._drop_owner(owner)
            if now >= self._next_sweep or (writing and self._total >= self.max_total_bytes):
                self.purge_expired()
            # Looking around does not create an entry; only stored data is tracked.
            if owner in self._owners:
                self._last_access[owner] = now

    def numbers(self, key: Key) -> list[int]:
        with self._lock:
            return sorted(self._owners.get(key[0], {}).get(key, {}))

    def read(self, key: Key, number: int) -> bytes:
        with self._lock:
            try:
                return self._owners[key[0]][key][number]
            except KeyError:
                raise FileNotFoundError(f"r{number}.json") from None

    def create(self, key: Key, number: int, content: bytes) -> None:
        with self._lock:
            revisions = self._owners.setdefault(key[0], {}).setdefault(key, {})
            if number in revisions:
                raise FileExistsError(f"r{number}.json")
            revisions[number] = content
            self._total += len(content)
            self._last_access[key[0]] = self._clock()

    def size(self, key: Key, number: int) -> int:
        with self._lock:
            return len(self._owners.get(key[0], {}).get(key, {}).get(number, b""))

    def remove(self, key: Key, number: int) -> None:
        with self._lock:
            content = self._owners.get(key[0], {}).get(key, {}).pop(number, None)
            if content is not None:
                self._total -= len(content)
            self._total -= len(self._reports.get(key[0], {}).pop((key, number), b""))

    def _under(self, key: Key):
        return [
            (stored, revisions)
            for stored, revisions in self._owners.get(key[0], {}).items()
            if stored[: len(key)] == key and revisions
        ]

    def children(self, key: Key) -> list[str]:
        with self._lock:
            return sorted({stored[len(key)] for stored, _ in self._under(key) if len(stored) > len(key)})

    def usage(self, key: Key) -> int:
        with self._lock:
            return sum(len(content) for _, revisions in self._under(key) for content in revisions.values())

    def delete_tree(self, key: Key) -> None:
        with self._lock:
            owned = self._owners.get(key[0], {})
            self.drop_reports(key)
            for stored, revisions in self._under(key):
                self._total -= sum(len(content) for content in revisions.values())
                del owned[stored]
            if not any(owned.values()):
                self._drop_owner(key[0])

    def read_report(self, key: Key, number: int) -> bytes | None:
        with self._lock:
            return self._reports.get(key[0], {}).get((key, number))

    def write_report(self, key: Key, number: int, content: bytes) -> None:
        with self._lock:
            stored = self._reports.setdefault(key[0], {})
            added = len(content) - len(stored.get((key, number), b""))
            if self._total + added > self.max_total_bytes:
                return  # a cache never takes room that work could need
            stored[(key, number)] = content
            self._total += added

    def _reports_under(self, key: Key):
        return [item for item in self._reports.get(key[0], {}) if item[0][: len(key)] == key]

    def report_usage(self, key: Key) -> int:
        with self._lock:
            stored = self._reports.get(key[0], {})
            return sum(len(stored[item]) for item in self._reports_under(key))

    def drop_reports(self, key: Key) -> None:
        with self._lock:
            stored = self._reports.get(key[0], {})
            for item in self._reports_under(key):
                self._total -= len(stored.pop(item))

    # A stopped process takes memory storage with it, so no restore is left half done.
    def begin_restore(self, project: Key, world_spec_number: int, npcs: dict[str, bytes]) -> None:
        pass

    def finish_restore(self, project: Key) -> int:
        return 0

    def check_room(self, added_bytes: int) -> None:
        with self._lock:
            if self._total + added_bytes > self.max_total_bytes:
                # Cached reports can be recomputed, so they go first.
                for owner in list(self._reports):
                    self.drop_reports((owner,))
            if self._total + added_bytes > self.max_total_bytes:
                raise StorageFullError(
                    "This server has no room for more unsaved work. Download your project bundle and try later."
                )


def _check_file_name(kind: str, identifier: str, others: list[str] | tuple = ()) -> None:
    """project_id and npc_id become file names in an exported Unity project, so they are
    refused when saved rather than when someone first tries to export."""
    if is_windows_reserved(identifier):
        raise InvalidRequestError(f"{kind} '{identifier}' is a reserved file name on Windows; use another id")
    for other in others:
        if other != identifier and other.lower() == identifier.lower():
            raise InvalidRequestError(
                f"{kind} '{identifier}' differs from '{other}' only in letter case, which Windows "
                "and macOS treat as the same file; use another id"
            )


def _check_text(value: str, what: str, maximum: int, required: bool) -> str:
    text = value.strip() if isinstance(value, str) else None
    if text is None or len(text) > maximum or (required and not text):
        raise InvalidRequestError(f"{what} must be {'1 to' if required else 'at most'} {maximum} characters")
    return text


class _Pending:
    """One revision that is checked and serialized but not yet written."""

    def __init__(self, key: Key, number: int, revision: Revision, content: bytes) -> None:
        self.key, self.number, self.revision, self.content = key, number, revision, content


class DocumentStore:
    """All rules live here; the backend only keeps bytes. `DocumentStore(root)` stores files."""

    def __init__(self, root: Path | None = None, policy: StoragePolicy | None = None, backend=None) -> None:
        self.backend = backend or FileBackend(root if root is not None else DEFAULT_ROOT)
        self.policy = policy or (MEMORY_POLICY if self.backend.mode == "memory" else FILE_POLICY)

    @property
    def mode(self) -> str:
        return self.backend.mode

    def cleanup_orphans(self) -> int:
        """Call once at startup. Memory storage has nothing left over from earlier runs."""
        cleanup = getattr(self.backend, "cleanup_orphans", None)
        if cleanup is None:
            return 0
        with _write_lock:
            return cleanup()

    # --- keys and reading --------------------------------------------------------------

    def _owner(self, owner_id: str, writing: bool = False) -> str:
        owner = _owner_name(owner_id)
        self.backend.touch(owner, writing)
        return owner

    @staticmethod
    def _project_key(owner: str, project_id: str) -> Key:
        return (owner, "projects", _safe_name(project_id))

    def _spec_key(self, owner: str, project_id: str) -> Key:
        return (*self._project_key(owner, project_id), "world-spec")

    def _npc_key(self, owner: str, project_id: str, npc_id: str) -> Key:
        return (*self._project_key(owner, project_id), "npcs", _safe_name(npc_id))

    def _read_record(self, key: Key, number: int) -> dict:
        try:
            record = json.loads(self.backend.read(key, number).decode("utf-8"))
        except FileNotFoundError:
            raise NotFoundError("not found") from None
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
            raise CorruptDocumentError(f"cannot read revision r{number}") from exc
        if not isinstance(record, dict) or record.get("revision_id") != f"r{number}":
            raise CorruptDocumentError(f"revision r{number} has an unexpected format")
        return record

    def _read_selected(
        self, key: Key, revision_id: str | None, model: type, belongs: Callable[[Any], bool]
    ) -> tuple[Revision, dict]:
        numbers = self.backend.numbers(key)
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
        record = self._read_record(key, number)
        try:
            # No WorldSpec context here: an old revision stays readable after the spec changes.
            revision = Revision(
                revision_id=record["revision_id"],
                parent_revision_id=record["parent_revision_id"],
                reason=record["reason"],
                created_at=record["created_at"],
                document=model.model_validate(record["document"]),
                validation=record.get("validation"),
                # A damaged loss list must not read as "nothing was lost".
                import_losses=[ImportLoss.model_validate(item) for item in record.get("import_losses", [])],
            )
        except (KeyError, TypeError, ValidationError) as exc:
            raise CorruptDocumentError(f"revision r{number} has invalid content") from exc
        if not belongs(revision.document):
            raise CorruptDocumentError(f"revision r{number} belongs to a different id")
        return revision, record

    # --- writing and quotas ------------------------------------------------------------

    def _prepare(
        self,
        key: Key,
        number: int,
        document: Any,
        reason: str,
        validation: dict | None,
        extra: dict | None = None,
        import_losses: list[ImportLoss] | None = None,
    ) -> _Pending:
        """Build and serialize a revision, so bad or oversized content writes nothing."""
        revision = Revision(
            revision_id=f"r{number}",
            parent_revision_id=f"r{number - 1}" if number > 1 else None,
            reason=reason,
            created_at=datetime.now(UTC).isoformat(),
            document=document,
            validation=validation,
            import_losses=list(import_losses or []),
        )
        dumped = document.model_dump(mode="json")
        compact = {"ensure_ascii": False, "separators": (",", ":"), "allow_nan": False}
        size = len(json.dumps(dumped, **compact).encode("utf-8"))
        if size > self.policy.max_document_bytes:
            what = "NPC" if isinstance(document, NpcDocument) else "WorldSpec"
            raise DocumentTooLargeError(
                f"This {what} is {size} bytes; the limit is {self.policy.max_document_bytes}. "
                "Remove nodes, options or long text."
            )
        extra = dict(extra or {})
        if "project_created_at" in extra and extra["project_created_at"] is None:
            extra["project_created_at"] = revision.created_at
        record = {
            "revision_id": revision.revision_id,
            "parent_revision_id": revision.parent_revision_id,
            "reason": revision.reason,
            "created_at": revision.created_at,
            "document": dumped,
            "validation": validation,
            **({"import_losses": [loss.model_dump(mode="json") for loss in revision.import_losses]}
               if revision.import_losses else {}),
            **extra,
        }
        return _Pending(key, number, revision, json.dumps(record, **compact).encode("utf-8"))

    def _prunable(self, key: Key) -> list[int]:
        """Revisions to remove after one more is added: the oldest, keeping the first."""
        numbers = self.backend.numbers(key)
        excess = len(numbers) + 1 - max(2, self.policy.max_revisions)
        return numbers[1:][:excess] if excess > 0 else []

    def _commit(self, owner: str, pending: list[_Pending]) -> None:
        """Check size limits for all writes together, write them all or none, then prune.
        The caller holds the write lock and has checked count limits."""
        pruned = [(item.key, number) for item in pending for number in self._prunable(item.key)]
        added = sum(len(item.content) for item in pending) - sum(
            self.backend.size(key, number) for key, number in pruned
        )
        if self.backend.usage((owner,)) + added > self.policy.max_owner_bytes:
            raise OwnerQuotaError(
                "저장 한도 초과(요청 본문이 아니라 계정 총량). "
                f"Your stored work would exceed {self.policy.max_owner_bytes} bytes. "
                "Delete an NPC or a project you no longer need."
            )
        # Cached reports count toward the owner total but give way to documents.
        if self.backend.usage((owner,)) + added + self.backend.report_usage((owner,)) > self.policy.max_owner_bytes:
            self.backend.drop_reports((owner,))
        self.backend.check_room(max(0, added))
        written = []
        try:
            for item in pending:
                try:
                    self.backend.create(item.key, item.number, item.content)
                except FileExistsError:
                    raise RevisionConflictError(item.revision.revision_id) from None
                written.append(item)
        except BaseException:
            for item in written:
                self.backend.remove(item.key, item.number)
            raise
        for key, number in pruned:
            self.backend.remove(key, number)

    def _project_names(self, owner: str) -> list[str]:
        return [
            name
            for name in self.backend.children((owner, "projects"))
            if self.backend.numbers((owner, "projects", name, "world-spec"))
        ]

    def _npc_names(self, owner: str, project_id: str) -> list[str]:
        base = (*self._project_key(owner, project_id), "npcs")
        return [name for name in self.backend.children(base) if self.backend.numbers((*base, name))]

    def _stored_npc_ids(self, owner: str, project_id: str) -> list[str]:
        base = (*self._project_key(owner, project_id), "npcs")
        found = []
        for name in self._npc_names(owner, project_id):
            try:
                npc_id = self._stored_id((*base, name), "npc_id")
            except StorageError:
                continue  # an unreadable NPC must not block creating others
            if isinstance(npc_id, str):
                found.append(npc_id)
        return found

    def case_variants(self, owner_id: str, project_id: str) -> list[str]:
        """The owner's other project ids that differ from `project_id` only in letter case.
        Their exports would share one folder in a Unity project."""
        return self._case_variants(self._owner(owner_id), project_id)

    def _case_variants(self, owner: str, project_id: str) -> list[str]:
        found = []
        for name in self._project_names(owner):
            try:
                other = self._stored_id((owner, "projects", name, "world-spec"), "project_id")
            except StorageError:
                continue  # an unreadable project must not block creating others
            if isinstance(other, str) and other != project_id and other.lower() == project_id.lower():
                found.append(other)
        return sorted(found)

    def _require_project_room(self, owner: str) -> None:
        if len(self._project_names(owner)) >= self.policy.max_projects:
            raise QuotaExceededError(
                f"You already have {self.policy.max_projects} projects, the limit. Delete a project first."
            )

    def _require_npc_room(self, owner: str, project_id: str, adding: int = 1) -> None:
        if len(self._npc_names(owner, project_id)) + adding > self.policy.max_npcs_per_project:
            raise QuotaExceededError(
                f"A project holds at most {self.policy.max_npcs_per_project} NPCs. "
                "Delete an NPC from this project or use another project."
            )

    # --- cached validation reports -----------------------------------------------------

    def _cached_report(self, key: Key, number: int, spec_revision_id: str) -> dict | None:
        content = self.backend.read_report(key, number)
        if content is None:
            return None
        try:
            entry = json.loads(content.decode("utf-8"))
            current = (spec_revision_id, validation_report.VALIDATOR_VERSION)
            if (entry["world_spec_revision"], entry["validator_version"]) != current:
                return None
            report = entry["report"]
            return report if isinstance(report, dict) and "production_readiness" in report else None
        except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, RecursionError):
            return None  # a damaged cache is only a missing one

    def _store_report(self, owner: str, key: Key, number: int, spec_revision_id: str, report: dict) -> None:
        entry = {
            "world_spec_revision": spec_revision_id,
            "validator_version": validation_report.VALIDATOR_VERSION,
            "report": report,
        }
        content = json.dumps(entry, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        with _write_lock:
            if number not in self.backend.numbers(key):
                return  # deleted or pruned in the meantime
            used = self.backend.usage((owner,)) + self.backend.report_usage((owner,))
            if used - len(self.backend.read_report(key, number) or b"") + len(content) > self.policy.max_owner_bytes:
                return
            self.backend.write_report(key, number, content)

    def report_for(
        self,
        owner_id: str,
        project_id: str,
        revision: Revision,
        world_spec: Revision,
        compute_slot: Callable[[], Any] = contextlib.nullcontext,
    ) -> dict:
        """The validation report of an NPC revision against a WorldSpec revision, with the
        revision's unresolved import losses.

        It comes from the cache when possible. Otherwise it is computed inside
        `compute_slot()` (the API limits concurrent work there) and cached."""
        owner = self._owner(owner_id)
        key = self._npc_key(owner, project_id, revision.document.npc_id)
        number = int(revision.revision_id[1:])
        report = self._cached_report(key, number, world_spec.revision_id)
        if report is None:
            with compute_slot():
                report = validation_report.validate_npc(revision.document, world_spec.document)
                self._store_report(owner, key, number, world_spec.revision_id, report)
        return validation_report.apply_import_losses(report, revision.import_losses, revision.document)

    def cached_report(
        self, owner_id: str, project_id: str, revision: Revision, world_spec: Revision
    ) -> dict | None:
        """The cached report with import losses, or None without computing anything."""
        owner = self._owner(owner_id)
        key = self._npc_key(owner, project_id, revision.document.npc_id)
        report = self._cached_report(key, int(revision.revision_id[1:]), world_spec.revision_id)
        if report is None:
            return None
        return validation_report.apply_import_losses(report, revision.import_losses, revision.document)

    def _cache_new_revisions(
        self, owner_id: str, project_id: str, revisions: list[Revision], world_spec: Revision
    ) -> None:
        """Validate what was just written. Called after the write lock is released, so that
        validating does not hold up other owners. A failure only leaves the cache empty."""
        for revision in revisions:
            try:
                self.report_for(owner_id, project_id, revision, world_spec)
            except Exception:
                logger.warning("Could not validate a new revision; it will be validated when read")

    # --- projects and world specs ------------------------------------------------------

    def create_project(self, owner_id: str, world_spec: WorldSpec, name: str) -> Project:
        name = _check_text(name, "name", MAX_NAME_LENGTH, required=True)
        spec = WorldSpec.model_validate(world_spec.model_dump())
        _check_file_name("project_id", spec.project_id)
        with _write_lock:
            owner = self._owner(owner_id, writing=True)
            key = self._spec_key(owner, spec.project_id)
            if self.backend.numbers(key):
                raise AlreadyExistsError(f"project '{spec.project_id}' already exists")
            _check_file_name("project_id", spec.project_id, self._case_variants(owner, spec.project_id))
            # Files an interrupted restore left here must not become this project's NPCs.
            self.backend.delete_tree(self._project_key(owner, spec.project_id))
            self._require_project_room(owner)
            pending = self._prepare(
                key, 1, spec, "created", None, {"project_name": name, "project_created_at": None}
            )
            self._commit(owner, [pending])
        return Project(spec.project_id, name, pending.revision.created_at, pending.revision)

    def _get_project(self, owner: str, project_id: str) -> Project:
        key = self._spec_key(owner, project_id)

        def belongs(spec: WorldSpec) -> bool:
            return spec.project_id == project_id

        latest, record = self._read_selected(key, None, WorldSpec, belongs)
        name = record.get("project_name")
        if not isinstance(name, str):
            raise CorruptDocumentError("the project name is missing")
        created_at = record.get("project_created_at")
        if not isinstance(created_at, str):
            # Revisions written before the field existed: the first one has the time. Newer
            # records carry it, so that a damaged r1 does not take the whole project down.
            created_at = self._read_selected(key, "r1", WorldSpec, belongs)[0].created_at
        return Project(project_id, name, created_at, latest)

    def get_project(self, owner_id: str, project_id: str) -> Project:
        return self._get_project(self._owner(owner_id), project_id)

    def _stored_id(self, key: Key, field: str) -> str | None:
        record = self._read_record(key, self.backend.numbers(key)[-1])
        document = record.get("document")
        return document.get(field) if isinstance(document, dict) else None

    def list_projects(self, owner_id: str) -> list[Project]:
        owner = self._owner(owner_id)
        projects = []
        for directory in self._project_names(owner):
            try:
                project_id = self._stored_id((owner, "projects", directory, "world-spec"), "project_id")
                projects.append(self._get_project(owner, project_id))
            except StorageError:
                logger.warning("Skipping an unreadable project in %s", directory)
        return sorted(projects, key=lambda project: (project.created_at, project.project_id))

    def get_world_spec(self, owner_id: str, project_id: str, revision_id: str | None = None) -> Revision:
        owner = self._owner(owner_id)
        revision, _ = self._read_selected(
            self._spec_key(owner, project_id),
            revision_id,
            WorldSpec,
            lambda spec: spec.project_id == project_id,
        )
        return revision

    def _prepare_world_spec(
        self, owner: str, project_id: str, world_spec: WorldSpec, base_revision: Expected, reason: str
    ) -> _Pending:
        spec = WorldSpec.model_validate(world_spec.model_dump())
        if spec.project_id != project_id:
            raise InvalidRequestError("world_spec.project_id does not match the project")
        project = self._get_project(owner, project_id)
        latest = project.world_spec.revision_id
        if base_revision is None or not _matches(base_revision, latest):
            raise RevisionConflictError(latest)
        return self._prepare(
            self._spec_key(owner, project_id),
            int(latest[1:]) + 1,
            spec,
            reason,
            None,
            {"project_name": project.name, "project_created_at": project.created_at},
        )

    def save_world_spec(
        self, owner_id: str, project_id: str, world_spec: WorldSpec, base_revision: Expected, reason: str
    ) -> Revision:
        """Add a WorldSpec revision. Existing NPCs are not changed or re-validated here."""
        reason = _check_text(reason, "reason", MAX_REASON_LENGTH, required=False)
        with _write_lock:
            owner = self._owner(owner_id, writing=True)
            pending = self._prepare_world_spec(owner, project_id, world_spec, base_revision, reason)
            self._commit(owner, [pending])
        return pending.revision

    def delete_project(self, owner_id: str, project_id: str) -> int:
        """Delete everything in the project. Returns how many revisions were removed."""
        with _write_lock:
            owner = self._owner(owner_id, writing=True)
            spec_key = self._spec_key(owner, project_id)
            if not self.backend.numbers(spec_key):
                raise NotFoundError("not found")
            base = (*self._project_key(owner, project_id), "npcs")
            removed = len(self.backend.numbers(spec_key)) + sum(
                len(self.backend.numbers((*base, name))) for name in self._npc_names(owner, project_id)
            )
            self.backend.delete_tree(self._project_key(owner, project_id))
        return removed

    def restore_project(
        self,
        owner_id: str,
        world_spec: WorldSpec,
        name: str,
        documents: list[NpcDocument],
        import_losses: dict[str, list[ImportLoss]] | None = None,
        expected_revision: Expected | None = None,
    ) -> Project:
        """Recreate a project from a downloaded bundle: into a new project id, or into an
        existing project that has no NPCs. Everything is written, or nothing. Restoring into
        an existing project replaces its name and WorldSpec, so it needs `expected_revision`,
        the WorldSpec revision being replaced.

        `import_losses` maps npc_id to the losses the bundle recorded for it.

        NPC references are not checked: a bundle holds the latest revisions, which may
        predate the latest WorldSpec change, and restoring must not lose that work."""
        name = _check_text(name, "name", MAX_NAME_LENGTH, required=True)
        spec = WorldSpec.model_validate(world_spec.model_dump())
        checked = [assign_loc_keys(NpcDocument.model_validate(document.model_dump())) for document in documents]
        ids = [document.npc_id for document in checked]
        if len(set(ids)) != len(ids):
            raise InvalidRequestError("the bundle has two NPCs with the same npc_id")
        _check_file_name("project_id", spec.project_id)
        for npc_id in ids:
            _check_file_name("npc_id", npc_id, ids)
        with _write_lock:
            owner = self._owner(owner_id, writing=True)
            spec_key = self._spec_key(owner, spec.project_id)
            _check_file_name("project_id", spec.project_id, self._case_variants(owner, spec.project_id))
            project_key = self._project_key(owner, spec.project_id)
            # Undo an earlier restore that stopped part way, if cleanup has not done so.
            self.backend.finish_restore(project_key)
            existing = bool(self.backend.numbers(spec_key))
            if existing:
                if self._npc_names(owner, spec.project_id):
                    raise AlreadyExistsError(
                        "the project already has NPCs; delete it or restore into a new project id"
                    )
                current = self._get_project(owner, spec.project_id)
                latest = current.world_spec.revision_id
                if expected_revision is None:
                    raise PreconditionRequiredError(
                        "restoring into an existing project replaces its name and WorldSpec"
                    )
                if not _matches(expected_revision, latest):
                    raise RevisionConflictError(latest)
                number, created_at = int(latest[1:]) + 1, current.created_at
            else:
                self.backend.delete_tree(self._project_key(owner, spec.project_id))
                self._require_project_room(owner)
                number, created_at = 1, None
            if len(checked) > self.policy.max_npcs_per_project:
                self._require_npc_room(owner, spec.project_id, len(checked))
            # "restore" is no longer than the reasons it replaces, so a bundle taken near the
            # owner limit still fits when it is restored.
            pending = [
                self._prepare(
                    self._npc_key(owner, spec.project_id, document.npc_id),
                    1,
                    document,
                    "restore",
                    None,
                    import_losses=unresolved_losses((import_losses or {}).get(document.npc_id, []), document),
                )
                for document in checked
            ]
            # Last on purpose: writing the WorldSpec is what completes a restore. A new
            # project does not exist before it, so a process stopped part way leaves only
            # files that cleanup removes. In an existing project, begin_restore notes the
            # NPCs so that cleanup can tell them apart.
            pending.append(
                self._prepare(
                    spec_key,
                    number,
                    spec,
                    "restore",
                    None,
                    {"project_name": name, "project_created_at": created_at},
                )
            )
            if existing:
                self.backend.begin_restore(
                    project_key, number, {item.key[-1]: item.content for item in pending[:-1]}
                )
            try:
                self._commit(owner, pending)
            finally:
                if existing:
                    self.backend.finish_restore(project_key)
            project = self._get_project(owner, spec.project_id)
        self._cache_new_revisions(
            owner_id, spec.project_id, [item.revision for item in pending[:-1]], project.world_spec
        )
        return project

    # --- NPC revisions -----------------------------------------------------------------

    def create_npc(
        self,
        owner_id: str,
        project_id: str,
        document: NpcDocument,
        reason: str = "created",
        validation: dict | None = None,
        world_spec: WorldSpec | None = None,
        base_world_spec_revision: str | None = None,
        import_losses: list[ImportLoss] | None = None,
    ) -> Revision:
        """Create an NPC. With `world_spec`, that WorldSpec revision is saved together with
        the NPC (both or neither), as an import that adds vocabulary needs."""
        reason = _check_text(reason, "reason", MAX_REASON_LENGTH, required=False)
        with _write_lock:
            owner = self._owner(owner_id, writing=True)
            spec = self._get_project(owner, project_id).world_spec.document
            pending = []
            if world_spec is not None:
                spec_pending = self._prepare_world_spec(
                    owner, project_id, world_spec, base_world_spec_revision, reason
                )
                spec = spec_pending.revision.document
                pending.append(spec_pending)
            # Reject references the WorldSpec does not allow. Broken links are allowed
            # (design-v2.md 1.3.1). Raises pydantic.ValidationError.
            checked = assign_loc_keys(parse_npc_document(document.model_dump(), spec))
            key = self._npc_key(owner, project_id, checked.npc_id)
            if self.backend.numbers(key):
                raise AlreadyExistsError(f"NPC '{checked.npc_id}' already exists")
            _check_file_name("npc_id", checked.npc_id, self._stored_npc_ids(owner, project_id))
            self._require_npc_room(owner, project_id)
            losses = unresolved_losses(import_losses or [], checked)
            pending.append(self._prepare(key, 1, checked, reason, validation, import_losses=losses))
            self._commit(owner, pending)
            spec_revision = self._get_project(owner, project_id).world_spec
        self._cache_new_revisions(owner_id, project_id, [pending[-1].revision], spec_revision)
        return pending[-1].revision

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
            owner = self._owner(owner_id, writing=True)
            spec_revision = self._get_project(owner, project_id).world_spec
            checked = assign_loc_keys(parse_npc_document(document.model_dump(), spec_revision.document))
            latest = self._get_npc(owner, project_id, checked.npc_id, None)
            if base_revision != latest.revision_id:
                raise RevisionConflictError(latest.revision_id)
            pending = self._prepare(
                self._npc_key(owner, project_id, checked.npc_id),
                int(latest.revision_id[1:]) + 1,
                checked,
                reason,
                validation,
                # Carried forward here so that no caller can forget them.
                import_losses=unresolved_losses(latest.import_losses, checked),
            )
            self._commit(owner, [pending])
        self._cache_new_revisions(owner_id, project_id, [pending.revision], spec_revision)
        return pending.revision

    def delete_npc(self, owner_id: str, project_id: str, npc_id: str) -> int:
        """Delete every revision of an NPC. Returns how many were removed."""
        with _write_lock:
            owner = self._owner(owner_id, writing=True)
            key = self._npc_key(owner, project_id, npc_id)
            removed = len(self.backend.numbers(key))
            if not removed:
                raise NotFoundError("not found")
            self.backend.delete_tree(key)
        return removed

    def _get_npc(self, owner: str, project_id: str, npc_id: str, revision_id: str | None) -> Revision:
        revision, _ = self._read_selected(
            self._npc_key(owner, project_id, npc_id),
            revision_id,
            NpcDocument,
            lambda document: document.npc_id == npc_id,
        )
        return revision

    def get_npc(
        self, owner_id: str, project_id: str, npc_id: str, revision_id: str | None = None
    ) -> Revision:
        return self._get_npc(self._owner(owner_id), project_id, npc_id, revision_id)

    def list_npc_revisions(self, owner_id: str, project_id: str, npc_id: str) -> list[Revision]:
        """All kept revisions, oldest first."""
        owner = self._owner(owner_id)
        numbers = self.backend.numbers(self._npc_key(owner, project_id, npc_id))
        if not numbers:
            raise NotFoundError("not found")
        return [self._get_npc(owner, project_id, npc_id, f"r{number}") for number in numbers]

    def export_project(self, owner_id: str, project_id: str) -> tuple[Project, list[Revision]]:
        """A consistent snapshot for a download. An unreadable NPC is an error here: leaving
        it out would silently lose it when the bundle is restored."""
        with _write_lock:
            project = self.get_project(owner_id, project_id)
            return project, self.list_npcs(owner_id, project_id, strict=True)

    def list_npcs(self, owner_id: str, project_id: str, strict: bool = False) -> list[Revision]:
        """The latest revision of each NPC in the project, ordered by npc_id."""
        owner = self._owner(owner_id)
        self._get_project(owner, project_id)
        base = (*self._project_key(owner, project_id), "npcs")
        latest = []
        for directory in self._npc_names(owner, project_id):
            try:
                npc_id = self._stored_id((*base, directory), "npc_id")
                latest.append(self._get_npc(owner, project_id, npc_id, None))
            except StorageError:
                if strict:
                    raise CorruptDocumentError(f"an NPC in {directory} cannot be read") from None
                logger.warning("Skipping an unreadable NPC in %s", directory)
        return sorted(latest, key=lambda revision: revision.document.npc_id)
