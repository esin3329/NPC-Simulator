"""The Unity export zip (design-v2.md 3.1), read by com.npcsim.runtime's importers.

The same input gives the same bytes: entries are sorted, their times are fixed, and only
generated_at in the manifest reflects when the export was made.
"""

import csv
import hashlib
import io
import json
import re
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from export.runtime_package import PACKAGE_NAME, build_runtime_tarball
from npcdoc.ids import assign_loc_keys, is_windows_reserved
from storage.documents import Project, Revision
from validation import validate_npc
from validation.graph import Finding
from validation.report import add_findings


EXPORT_TYPE = "npcsim.unity-export"
EXPORT_FORMAT_VERSION = 1
SCHEMA_VERSION = "2.0"
RUNTIME_MIN_VERSION = "0.1.0"
RUNTIME_GIT_URL = (
    "https://github.com/esin3329/NPC-Simulator.git?path=/unity/com.npcsim.runtime#runtime-v0.1.0"
)
MANIFEST_NAME = "npcsim-manifest.json"
_TEMPLATE = Path(__file__).resolve().parent / "templates" / "README.md.tmpl"
_ZIP_ENTRY_TIME = (1980, 1, 1, 0, 0, 0)
# The id limits give at most 141 characters. This stays as a guard should they change.
MAX_ZIP_PATH = 160


class ExportNameError(ValueError):
    """The ids cannot become distinct files in a Unity project."""


@dataclass(frozen=True)
class UnityExport:
    file_name: str
    content: bytes
    manifest: dict


def _check_file_names(project_id: str, npc_ids: list[str], other_project_ids: tuple | list = ()) -> None:
    for other in other_project_ids:
        if other != project_id and other.lower() == project_id.lower():
            raise ExportNameError(
                f"project_id '{project_id}' and your project '{other}' differ only in letter case, so "
                "one Unity project cannot hold both. Download one project's bundle, restore it under "
                "another id, and delete the original"
            )
    for kind, identifier in [("project_id", project_id), *(("npc_id", item) for item in npc_ids)]:
        if is_windows_reserved(identifier):
            raise ExportNameError(
                f"{kind} '{identifier}' is a reserved file name on Windows; use a different id"
            )
    by_lower: dict[str, str] = {}
    for npc_id in npc_ids:
        other = by_lower.setdefault(npc_id.lower(), npc_id)
        if other != npc_id:
            # Windows and macOS would silently overwrite one file with the other.
            raise ExportNameError(
                f"npc_id '{other}' and '{npc_id}' differ only in letter case; rename one of them"
            )


def _json_bytes(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def _lines(document):
    """(location as the validator names it, line) for every line with text."""
    for node in document.nodes:
        yield f"nodes.{node.id}", node
        for option in node.options:
            yield f"nodes.{node.id}.options.{option.id}", option
    for line in document.ambient_lines:
        yield f"ambient_lines.{line.id}", line


def _shared_keys(documents) -> dict[str, dict[str, str]]:
    """loc_key -> {npc_id: where it uses the key} for keys that more than one NPC uses."""
    uses: dict[str, dict[str, str]] = {}
    for document in documents:
        for location, line in _lines(document):
            uses.setdefault(line.loc_key, {}).setdefault(document.npc_id, location)
    return {key: users for key, users in sorted(uses.items()) if len(users) > 1}


def _some(names: list[str], limit: int) -> str:
    return ", ".join(names[:limit]) + (f" 외 {len(names) - limit}개" if len(names) > limit else "")


def _shared_key_findings(shared: dict[str, dict[str, str]]) -> dict[str, list[Finding]]:
    """One finding per shared key for each NPC that uses it. A per-NPC report cannot see
    these, and the string table can hold only one of the lines (design-v2.md 1.3.1)."""
    findings: dict[str, list[Finding]] = {}
    for key, users in shared.items():
        for npc_id, location in users.items():
            others = [f"NPC '{other}'" for other in users if other != npc_id]
            more = f" and {len(others) - 3} more" if len(others) > 3 else ""
            findings.setdefault(npc_id, []).append(
                Finding("major", "duplicate_loc_key", location,
                        f"loc_key '{key}' is also used by {', '.join(others[:3])}{more}")
            )
    return findings


def _strings_csv(documents) -> tuple[bytes, list[str]]:
    """The string table and a warning for each key used twice. A key has one row: the first."""
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["loc_key", "ko"])
    first_use: dict[str, str] = {}
    warnings = []
    for document in documents:
        for _, line in _lines(document):
            if line.loc_key in first_use:
                warnings.append(
                    f"duplicate loc_key '{line.loc_key}' in NPC '{document.npc_id}': "
                    f"the table keeps the line from NPC '{first_use[line.loc_key]}'"
                )
                continue
            first_use[line.loc_key] = document.npc_id
            writer.writerow([line.loc_key, line.text])
    return output.getvalue().encode("utf-8"), warnings


def _skip_reason(report: dict) -> str:
    return next(
        (item["code"] for item in report["issue_details"] if item["severity"] == "critical"), "failed_validation"
    )


def _readme(
    project: Project, npcs: list[dict], skipped: list[dict], shared: dict, tarball_name: str | None
) -> bytes:
    if tarball_name:
        tarball_instruction = (
            f"이 zip의 `Packages/{tarball_name}`를 씁니다. `Packages/manifest.json`의 `dependencies`에 "
            f"`\"{PACKAGE_NAME}\": \"file:{tarball_name}\"`를 추가하거나, **Add package from tarball...**로 고릅니다."
        )
    else:
        tarball_instruction = (
            f"이 export에는 tarball이 없습니다. `include_runtime=true`로 다시 받으면 "
            f"`Packages/{PACKAGE_NAME}-<버전>.tgz`가 들어 있으며, `Packages/manifest.json`의 `dependencies`에 "
            f"`\"{PACKAGE_NAME}\": \"file:{PACKAGE_NAME}-<버전>.tgz\"`를 추가합니다."
        )
    spec = project.world_spec.document
    needs_review = [item["npc_id"] for item in npcs if item["readiness"] != "READY"]
    summary = [
        f"- 포함한 NPC {len(npcs)}개"
        + (f", 확인이 필요한 NPC: {', '.join(needs_review)}" if needs_review else ""),
        f"- 제외한 NPC {len(skipped)}개"
        + (f": {', '.join(item['npc_id'] + ' (' + item['reason'] + ')' for item in skipped)}" if skipped else ""),
    ]
    if shared:
        listed = [f"`{key}` ({_some(list(users), 5)})" for key, users in shared.items()]
        summary.append(
            f"- NPC끼리 겹치는 loc_key {len(shared)}개: {_some(listed, 10)}. "
            "`strings.ko.csv`에는 키마다 한 줄만 있어 첫 NPC의 대사만 들어갑니다. "
            "겹치는 키를 한쪽에서 바꾼 뒤 다시 export하세요."
        )
    values = {
        "project_name": " ".join(project.name.split()),
        "project_id": project.project_id,
        "git_url": RUNTIME_GIT_URL,
        "tarball_instruction": tarball_instruction,
        "actions": ", ".join(f"`{action}`" for action in spec.actions) or "없음",
        "summary": "\n".join(summary),
    }
    template = _TEMPLATE.read_text(encoding="utf-8")
    # One pass, so that text inside a value (a project name) is never expanded again.
    return re.sub(r"\{\{(\w+)\}\}", lambda match: values[match.group(1)], template).encode("utf-8")


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path in sorted(entries):
            info = zipfile.ZipInfo(path, date_time=_ZIP_ENTRY_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            # Fixed, so that the bytes do not depend on the server's operating system.
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, entries[path])
    return buffer.getvalue()


def build_unity_export(
    project: Project,
    revisions: list[Revision],
    *,
    generated_at: datetime,
    include_failed: bool = False,
    runtime_directory: Path | None = None,
    other_project_ids: tuple | list = (),
) -> UnityExport:
    """Build the zip from a project snapshot (DocumentStore.export_project).

    `generated_at` is a UTC time. With `runtime_directory`, the runtime package there is
    bundled under Packages/. `other_project_ids` are the owner's other projects that must
    not share this one's folder. Raises ExportNameError or RuntimePackageError."""
    spec = project.world_spec.document
    ordered = sorted(revisions, key=lambda revision: revision.document.npc_id)
    npc_ids = [revision.document.npc_id for revision in ordered]
    _check_file_names(project.project_id, npc_ids, other_project_ids)

    files: dict[str, bytes] = {"WorldSpec.npcworld.json": _json_bytes(spec.model_dump(mode="json"))}
    checked = []
    for revision in ordered:
        # Stored documents already have keys; this only fills them for older data.
        document = assign_loc_keys(revision.document)
        report = validate_npc(document, spec, import_losses=revision.import_losses)
        included = report["production_readiness"] != "FAILED" or include_failed
        checked.append((revision, document, report, included))
    exported = [document for _, document, _, included in checked if included]
    # Only the NPCs in this zip share its string table. A key is never changed here.
    shared = _shared_keys(exported)
    shared_findings = _shared_key_findings(shared)

    npcs, skipped, reports = [], [], []
    for revision, document, report, included in checked:
        npc_id = document.npc_id
        if included:
            report = add_findings(report, shared_findings.get(npc_id, []))
        readiness = report["production_readiness"]
        reports.append(
            {"npc_id": npc_id, "revision_id": revision.revision_id, "included": included, "report": report}
        )
        if not included:
            skipped.append({"npc_id": npc_id, "readiness": readiness, "reason": _skip_reason(report)})
            continue
        path = f"Npcs/{npc_id}.npc.json"
        files[path] = _json_bytes(document.model_dump(mode="json"))
        npcs.append(
            {
                "npc_id": npc_id,
                "revision_id": revision.revision_id,
                "readiness": readiness,
                "file": path,
                "import_losses": len(report["import_losses"]),
            }
        )

    tarball_name = tarball = None
    if runtime_directory is not None:
        _, tarball_name, tarball = build_runtime_tarball(runtime_directory)

    files["Localization/strings.ko.csv"], warnings = _strings_csv(exported)
    files["Reports/validation-report.json"] = _json_bytes(
        {"project_id": project.project_id, "world_spec_revision": project.world_spec.revision_id, "npcs": reports}
    )
    files["README.md"] = _readme(project, npcs, skipped, shared, tarball_name)

    manifest = {
        "export_type": EXPORT_TYPE,
        "export_format_version": EXPORT_FORMAT_VERSION,
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "project": {
            "project_id": project.project_id,
            "name": project.name,
            "world_spec_revision": project.world_spec.revision_id,
        },
        "runtime": {
            "package": PACKAGE_NAME,
            "min_version": RUNTIME_MIN_VERSION,
            "git_url": RUNTIME_GIT_URL,
            "bundled_tgz": f"Packages/{tarball_name}" if tarball_name else None,
        },
        "npcs": npcs,
        "skipped": skipped,
        "warnings": warnings,
        "files": [{"path": path, "sha256": hashlib.sha256(files[path]).hexdigest()} for path in sorted(files)],
    }
    root = f"Assets/NpcSim/{project.project_id}/"
    entries = {root + path: content for path, content in files.items()}
    entries[root + MANIFEST_NAME] = _json_bytes(manifest)
    if tarball_name:
        entries[f"Packages/{tarball_name}"] = tarball
    too_long = max(entries, key=len)
    if len(too_long) > MAX_ZIP_PATH:
        raise ExportNameError(
            f"the path '{too_long}' is longer than {MAX_ZIP_PATH} characters, too long for Windows; "
            "use shorter ids"
        )
    file_name = f"npcsim-{project.project_id}-{generated_at.strftime('%Y%m%d-%H%M%S')}.zip"
    return UnityExport(file_name, _zip_bytes(entries), manifest)
