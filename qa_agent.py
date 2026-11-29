import json
import re
from typing import Any

from pydantic import ValidationError

from schemas import NpcBlueprint


CODE_FENCE_RE = re.compile(r"^```(?:csharp|cs|c#)?\s*|\s*```$", re.IGNORECASE)


def strip_code_fence(value: str) -> str:
    return CODE_FENCE_RE.sub("", str(value or "")).strip()


def _parse_json(value: str) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(value, str):
        return None, "Blueprint response must be text."
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        return None, f"Blueprint JSON parsing failed: {exc.msg} at line {exc.lineno}, column {exc.colno}."

    if not isinstance(parsed, dict):
        return None, "Blueprint root must be a JSON object."
    return parsed, None


def _validate_blueprint(blueprint: dict[str, Any], max_dialogue_depth: int) -> list[str]:
    try:
        NpcBlueprint.model_validate(blueprint, context={"max_dialogue_depth": max_dialogue_depth})
    except ValidationError as exc:
        issues = []
        for error in exc.errors():
            location = ".".join(str(part) for part in error["loc"]) or "blueprint"
            issues.append(f"Blueprint validation failed at {location}: {error['msg']}")
        return issues
    return []


def _mask_csharp_non_code(code: str) -> tuple[str, list[str]]:
    masked = list(code)
    issues = []
    index = 0
    length = len(code)
    state = "code"
    verbatim = False
    literal_start = None

    def blank(start: int, end: int) -> None:
        for position in range(start, end):
            if masked[position] not in "\r\n":
                masked[position] = " "

    while index < length:
        char = code[index]
        next_char = code[index + 1] if index + 1 < length else ""

        if state == "line_comment":
            if char in "\r\n":
                state = "code"
            else:
                blank(index, index + 1)
            index += 1
            continue

        if state == "block_comment":
            if char == "*" and next_char == "/":
                blank(index, index + 2)
                index += 2
                state = "code"
            else:
                blank(index, index + 1)
                index += 1
            continue

        if state in {"string", "character"}:
            blank(index, index + 1)
            if state == "string" and verbatim and char == '"' and next_char == '"':
                blank(index + 1, index + 2)
                index += 2
                continue
            if not verbatim and char == "\\":
                if next_char:
                    blank(index + 1, index + 2)
                    index += 2
                else:
                    index += 1
                continue
            if (state == "string" and char == '"') or (state == "character" and char == "'"):
                if literal_start is not None:
                    masked[literal_start] = "x"
                state = "code"
            elif char in "\r\n":
                issues.append("Generated C# code contains an unterminated string or character literal.")
                state = "code"
            index += 1
            continue

        if char == "/" and next_char == "/":
            blank(index, index + 2)
            index += 2
            state = "line_comment"
            continue
        if char == "/" and next_char == "*":
            blank(index, index + 2)
            index += 2
            state = "block_comment"
            continue

        prefix_length = 0
        is_verbatim = False
        for prefix in ('$@"', '@$"', '$"', '@"'):
            if code.startswith(prefix, index):
                prefix_length = len(prefix)
                is_verbatim = "@" in prefix
                break
        if prefix_length:
            literal_start = index
            blank(index, index + prefix_length)
            index += prefix_length
            state = "string"
            verbatim = is_verbatim
            continue
        if char == '"':
            literal_start = index
            blank(index, index + 1)
            index += 1
            state = "string"
            verbatim = False
            continue
        if char == "'":
            literal_start = index
            blank(index, index + 1)
            index += 1
            state = "character"
            verbatim = False
            continue

        index += 1

    if state == "block_comment":
        issues.append("Generated C# code contains an unterminated block comment.")
    elif state in {"string", "character"}:
        issues.append("Generated C# code contains an unterminated string or character literal.")

    return "".join(masked), issues


def _balanced_delimiters(code: str) -> list[str]:
    masked, issues = _mask_csharp_non_code(code)
    pairs = {")": "(", "]": "[", "}": "{"}
    stack = []
    for index, char in enumerate(masked):
        if char in "({[":
            stack.append((char, index))
        elif char in pairs:
            if not stack or stack[-1][0] != pairs[char]:
                issues.append(f"Generated C# code contains a mismatched '{char}' delimiter.")
            else:
                stack.pop()
    if stack:
        issues.append(f"Generated C# code contains an unclosed '{stack[-1][0]}' delimiter.")
    return issues


def _method_body(code: str, name: str) -> str | None:
    declaration = re.search(
        rf"\b(?:(?:public|private|protected|internal)\s+)?(?:[\w<>\[\],?.]+\s+)+{re.escape(name)}\s*\([^)]*\)\s*\{{",
        code,
    )
    if not declaration:
        return None
    opening = code.find("{", declaration.start(), declaration.end())
    depth = 1
    for index in range(opening + 1, len(code)):
        if code[index] == "{":
            depth += 1
        elif code[index] == "}":
            depth -= 1
            if depth == 0:
                return code[opening + 1:index]
    return None

def _validate_code(code: str) -> list[str]:
    clean_code = strip_code_fence(code)
    if not clean_code:
        return ["Generated C# code is empty."]

    code_without_literals, issues = _mask_csharp_non_code(clean_code)
    issues.extend(_balanced_delimiters(clean_code))

    required_patterns = {
        "UnityEngine import": r"\busing\s+UnityEngine\s*;",
        "class declaration": r"\bpublic\s+class\s+\w+",
        "MonoBehaviour inheritance": r":\s*MonoBehaviour\b",
        "enum state machine": r"\benum\s+\w+",
    }
    for label, pattern in required_patterns.items():
        if not re.search(pattern, code_without_literals):
            issues.append(f"Missing {label} in generated C# code.")

    for name in ("StartDialogue", "ChooseOption", "CheckCondition", "EvaluateCondition", "MeetsCondition"):
        body = _method_body(code_without_literals, name)
        if body is not None and not body.strip():
            issues.append(f"Generated C# {name} method has an empty body.")

    for name in ("StartDialogue", "ChooseOption"):
        if _method_body(code_without_literals, name) is None:
            issues.append(f"Missing {name} method definition in generated C# code.")
        elif not re.search(rf"\bpublic\s+(?:[\w<>\[\],?.]+\s+)+{name}\s*\(", code_without_literals):
            issues.append(f"Generated C# {name} method must be public.")
    for name in ("CheckCondition", "EvaluateCondition", "MeetsCondition"):
        body = _method_body(code_without_literals, name)
        if body is not None:
            if re.fullmatch(r"\s*return\s+(?:true|false)\s*;\s*", body):
                issues.append(f"Generated C# {name} method returns a constant instead of evaluating conditions.")
            break
    else:
        issues.append("Missing condition-checking method definition in generated C# code.")

    if re.search(r"=\s*;", code_without_literals):
        issues.append("Generated C# code contains an assignment with no right-hand expression.")
    if re.search(r"\b(TODO|placeholder)\b|\.\.\.", clean_code, re.IGNORECASE):
        issues.append("Generated C# code contains placeholder text.")

    return list(dict.fromkeys(issues))
def _severity_for_issue(issue: str) -> str:
    lower = issue.lower()
    if any(
        token in lower
        for token in ("parsing failed", "blueprint validation failed", "blueprint root", "missing or invalid")
    ):
        return "critical"
    if any(token in lower for token in ("missing", "mismatched", "unclosed", "empty body", "unknown state")):
        return "major"
    return "minor"


def _group_issues_by_severity(issues: list[str]) -> dict[str, list[str]]:
    grouped = {"critical": [], "major": [], "minor": []}
    for issue in issues:
        grouped[_severity_for_issue(issue)].append(issue)
    return grouped


def run_qa_agent(
    blueprint_json_str: str,
    code: str,
    attempt: int = 1,
    max_dialogue_depth: int = 3,
) -> dict[str, Any]:
    issues = []
    schema_valid = True
    dialogue_tree_valid = True

    blueprint, parse_error = _parse_json(blueprint_json_str)
    if parse_error:
        issues.append(parse_error)
        schema_valid = False
        dialogue_tree_valid = False
    else:
        blueprint_issues = _validate_blueprint(blueprint, max_dialogue_depth)
        issues.extend(blueprint_issues)
        schema_valid = not blueprint_issues
        dialogue_tree_valid = not any(
            token in issue.lower()
            for issue in blueprint_issues
            for token in ("dialogue_system", "root_node", "state_context", "dialogue tree")
        )

    code_issues = _validate_code(code)
    issues.extend(code_issues)
    unity_code_valid = not code_issues

    issues_by_severity = _group_issues_by_severity(issues)
    critical_count = len(issues_by_severity["critical"])
    major_count = len(issues_by_severity["major"])
    minor_count = len(issues_by_severity["minor"])
    overall_score = max(0, 100 - critical_count * 35 - major_count * 15 - minor_count * 5)
    if critical_count:
        production_readiness = "FAILED"
    elif issues:
        production_readiness = "NEEDS_REVIEW"
    else:
        production_readiness = "NEEDS_UNITY_COMPILE"

    return {
        "agent": "qa_agent",
        "attempt": attempt,
        "status": "PASSED" if not issues else "FAILED",
        "issue_count": len(issues),
        "issues": issues,
        "warnings": ["Unity compilation and runtime behavior have not been validated."],
        "overall_score": overall_score,
        "schema_valid": schema_valid,
        "dialogue_tree_valid": dialogue_tree_valid,
        "unity_code_valid": unity_code_valid,
        "unity_compile_validated": False,
        "validation_level": "STATIC_STRUCTURE_ONLY",
        "production_readiness": production_readiness,
        "issues_by_severity": issues_by_severity,
    }


def run_self_healing_agent(
    blueprint_json_str: str,
    code: str,
    qa_report: dict[str, Any],
    api_key: str | None = None,
) -> str:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key) if api_key else genai.Client()

    system_instruction = (
        "You are a senior Unity C# repair agent. "
        "Return ONLY a complete corrected Unity C# code block. "
        "Do not explain your changes."
    )
    prompt = (
        "Repair only the static C# issues listed in the QA report. "
        "Preserve the NPC behavior from the validated JSON blueprint. "
        "Do not claim that Unity compilation or runtime testing was performed.\n\n"
        f"JSON blueprint:\n{blueprint_json_str}\n\n"
        f"Current C# code:\n{code}\n\n"
        f"QA report:\n{json.dumps(qa_report, ensure_ascii=False, indent=2)}"
    )

    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=prompt,
        config=types.GenerateContentConfig(
            system_instruction=system_instruction,
            temperature=0.1,
        ),
    )
    return response.text


