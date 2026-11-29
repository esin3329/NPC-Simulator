"""Package a generation bundle as a zip that can be dropped into a Unity project.

Bundles can come from a client (POST export), so no bundle value is used as a zip entry
name unless it has been reduced to a plain C# identifier.
"""

import io
import json
import re
import zipfile
from typing import Any

from qa_agent import strip_code_fence, _strip_literals


MAX_CLASS_NAME_LENGTH = 100
MAX_EXPORT_BYTES = 2 * 1024 * 1024

_MONOBEHAVIOUR_CLASS_RE = re.compile(
    r"\bclass\s+([A-Za-z_]\w*)\s*:\s*(?:UnityEngine\s*\.\s*)?MonoBehaviour\b", re.ASCII
)
_ANY_CLASS_RE = re.compile(r"\bclass\s+([A-Za-z_]\w*)", re.ASCII)


class ExportError(ValueError):
    """The bundle cannot be turned into a Unity package."""


class ExportTooLargeError(ExportError):
    pass


def _fallback_class_name(system_name: Any) -> str:
    parts = re.split(r"[^a-zA-Z0-9]+", system_name) if isinstance(system_name, str) else []
    name = "".join(part.capitalize() for part in parts if part) or "GeneratedNpc"
    if name[0].isdigit():
        name = f"Npc{name}"
    return f"{name[: MAX_CLASS_NAME_LENGTH - len('Controller')]}Controller"


def resolve_class_name(code: str, system_name: Any = None) -> str:
    """Unity only attaches a script whose file name matches its MonoBehaviour class, so that
    class wins over helper classes declared earlier in the same file."""
    code_only = _strip_literals(strip_code_fence(code), keep_comments=False)
    match = _MONOBEHAVIOUR_CLASS_RE.search(code_only) or _ANY_CLASS_RE.search(code_only)
    if match and len(match.group(1)) <= MAX_CLASS_NAME_LENGTH:
        return match.group(1)
    return _fallback_class_name(system_name)


def _parse_if_json(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


def _to_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def _one_line(value: Any) -> str:
    return " ".join(str(value).split())


def _build_readme(class_name: str, blueprint: dict, qa_report: dict) -> str:
    profile = blueprint.get("npc_profile")
    profile = profile if isinstance(profile, dict) else {}
    issues = qa_report.get("issues")
    issues = issues if isinstance(issues, list) else []

    lines = [
        "NPC Simulator - Unity 적용 방법",
        "",
        f"NPC: {_one_line(profile.get('display_name') or class_name)}",
        f"QA 상태: {_one_line(qa_report.get('status') or 'UNKNOWN')}"
        f" / {_one_line(qa_report.get('production_readiness') or 'UNKNOWN')}",
        "",
        "적용 순서",
        f"1. {class_name}.cs를 Unity 프로젝트의 Assets/Scripts 폴더(또는 그 하위 폴더)에 복사합니다.",
        "   MonoBehaviour 스크립트는 파일 이름과 클래스 이름이 같아야 하므로 파일명을 바꾸지 마세요.",
        "2. Unity Editor로 돌아가 컴파일이 끝날 때까지 기다린 뒤 Console에 오류가 없는지 확인합니다.",
        f"3. NPC로 쓸 GameObject를 선택하고 Add Component에서 {class_name}를 추가합니다.",
        "4. 상호작용 코드나 UI 버튼에서 StartDialogue()를 호출하고,",
        "   플레이어가 선택지를 고르면 ChooseOption(index)를 호출합니다.",
        "   대사와 선택지를 화면에 표시하는 UI는 직접 연결해야 합니다.",
        "",
        "파일 구성",
        f"- {class_name}.cs : NPC FSM 컨트롤러",
        "- blueprint.json : NPC 설계서(상태, 대화 트리). 참고용입니다.",
        "- bonus_dialogues.json : 추가 대사. 필요한 것을 골라 직접 연결합니다.",
        "- qa_report.json : 자동 QA 결과",
        "",
        "주의",
        "자동 QA는 코드 텍스트와 설계서 구조를 검사할 뿐 Unity에서 컴파일하거나 실행하지 않습니다.",
        "QA를 통과했더라도 위 2번 단계에서 직접 확인하세요.",
    ]
    if issues:
        lines += ["", "해결되지 않은 QA 이슈"]
        lines += [f"- {_one_line(issue)}" for issue in issues]
    return "\n".join(lines) + "\n"


def build_unity_export(bundle: dict[str, Any]) -> tuple[str, bytes]:
    """Return (download filename, zip bytes) for a generation bundle."""
    raw_code = bundle.get("code")
    code = strip_code_fence(raw_code) if isinstance(raw_code, str) else ""
    if not code:
        raise ExportError("This bundle has no C# code to export.")

    blueprint = _parse_if_json(bundle.get("blueprint"))
    if not isinstance(blueprint, dict) or not blueprint:
        raise ExportError("This bundle has no valid blueprint JSON object to export.")

    qa_report = _parse_if_json(bundle.get("qa_report"))
    qa_report = qa_report if isinstance(qa_report, dict) else {}

    # The bulk generator returns raw text when the model does not answer with a JSON list.
    bonus = _parse_if_json(bundle.get("bonus_assets"))
    if isinstance(bonus, str):
        bonus = {"raw_text": bonus}
    elif bonus is None:
        bonus = []

    profile = blueprint.get("npc_profile")
    class_name = resolve_class_name(code, profile.get("system_name") if isinstance(profile, dict) else None)

    try:
        files = {
            f"{class_name}.cs": code + "\n",
            "blueprint.json": _to_json(blueprint),
            "bonus_dialogues.json": _to_json(bonus),
            "qa_report.json": _to_json(qa_report),
            "README.txt": _build_readme(class_name, blueprint, qa_report),
        }
        encoded = {name: content.encode("utf-8") for name, content in files.items()}
    except (UnicodeEncodeError, RecursionError) as exc:
        raise ExportError("This bundle contains text that cannot be written to a file.") from exc

    if sum(len(content) for content in encoded.values()) > MAX_EXPORT_BYTES:
        raise ExportTooLargeError("This bundle is too large to export.")

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in encoded.items():
            archive.writestr(name, content)
    return f"{class_name}_unity.zip", buffer.getvalue()
