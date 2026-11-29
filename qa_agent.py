import json
import re
from typing import Any

from pydantic import ValidationError

from schemas import NpcBlueprint


CODE_FENCE_RE = re.compile(r"^```(?:csharp|cs|c#)?\s*|\s*```$", re.IGNORECASE)
FENCED_BLOCK_RE = re.compile(r"```[^\n`]*\n(.*?)(?:```|\Z)", re.DOTALL)
_UNITY_BLOCK_HINT_RE = re.compile(r"\busing\s+UnityEngine\s*;|:\s*MonoBehaviour\b")


def strip_code_fence(value: str) -> str:
    """Return only the C# source, dropping markdown fences and any prose around them.

    When the model emits several fenced blocks (e.g. a usage example and the controller),
    prefer the block that looks like the Unity controller, then the longest one."""
    text = str(value or "")
    blocks = [block.strip() for block in FENCED_BLOCK_RE.findall(text)]
    if blocks:
        unity_blocks = [block for block in blocks if _UNITY_BLOCK_HINT_RE.search(block)]
        return max(unity_blocks or blocks, key=len)
    return CODE_FENCE_RE.sub("", text).strip()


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



def _literal_end(code: str, start: int) -> tuple[int, str, bool] | None:
    """If a comment or string/char literal starts at `start`, return (end, kind, terminated)."""
    n = len(code)
    if code.startswith("//", start):
        newline = code.find("\n", start)
        return (n if newline == -1 else newline), "comment", True
    if code.startswith("/*", start):
        close = code.find("*/", start + 2)
        return (n, "comment", False) if close == -1 else (close + 2, "comment", True)

    prefix_len = 0
    while prefix_len < 2 and start + prefix_len < n and code[start + prefix_len] in "$@":
        prefix_len += 1
    quote = start + prefix_len
    if quote < n and code[quote] == '"':
        prefix = code[start:quote]
        if len(set(prefix)) != len(prefix):  # "$$" / "@@" are not handled as prefixes
            return None
        end, terminated = _string_end(code, quote + 1, verbatim="@" in prefix, interpolated="$" in prefix)
        return end, "string", terminated

    if code[start] == "'":
        # Char literal: scan a short distance for the closing quote ('\u0041' is 8 chars).
        j = start + 1
        limit = min(n, start + 12)
        while j < limit and code[j] not in "'\n":
            j += 2 if code[j] == "\\" else 1
        if j < n and code[j] == "'" and j > start + 1:
            return j + 1, "string", True
        return start + 1, "string", False
    return None


def _string_end(code: str, j: int, verbatim: bool, interpolated: bool) -> tuple[int, bool]:
    n = len(code)
    while j < n:
        char = code[j]
        nxt = code[j + 1] if j + 1 < n else ""
        if interpolated and char == "{":
            if nxt == "{":
                j += 2
                continue
            j = _hole_end(code, j + 1)
            continue
        if interpolated and char == "}" and nxt == "}":
            j += 2
            continue
        if verbatim:
            if char == '"':
                if nxt == '"':
                    j += 2
                    continue
                return j + 1, True
        else:
            if char == "\\":
                j += 2
                continue
            if char == '"':
                return j + 1, True
            if char == "\n":
                return j, False
        j += 1
    return n, False


def _hole_end(code: str, j: int) -> int:
    """Skip an interpolation hole `{ ... }`, including nested strings such as {(ok ? "a" : "")}."""
    n = len(code)
    depth = 1
    while j < n:
        literal = _literal_end(code, j)
        if literal:
            j = literal[0]
            continue
        if code[j] == "{":
            depth += 1
        elif code[j] == "}":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return n


def _mask_csharp_non_code(code: str, keep_comments: bool = False) -> tuple[str, list[str]]:
    """Blank out string/char literals (and comments unless keep_comments) while keeping offsets
    and newlines, so dialogue text such as "그건... 잊혀진 기록이야" or ":)" never reaches the code
    checks. Interpolated strings are masked whole, including their holes. A masked literal keeps
    an "x" at its first position so `x = "...";` does not look like an empty assignment."""
    masked = list(code)
    issues = []
    i = 0
    n = len(code)
    while i < n:
        literal = _literal_end(code, i)
        if not literal:
            i += 1
            continue
        end, kind, terminated = literal
        if not terminated:
            issues.append(
                "Generated C# code contains an unterminated block comment."
                if kind == "comment"
                else "Generated C# code contains an unterminated string or character literal."
            )
        if kind == "string" or not keep_comments:
            for position in range(i, end):
                if masked[position] not in "\r\n":
                    masked[position] = " "
            if kind == "string":
                masked[i] = "x"
        i = max(end, i + 1)
    return "".join(masked), list(dict.fromkeys(issues))


def find_unity_class_name(code: str) -> str | None:
    """Return the class the .cs file should be named after. Unity only attaches a script whose
    file name matches its MonoBehaviour class, so that class wins over helper classes declared
    earlier in the file. Falls back to the first class, or None when there is none."""
    masked, _ = _mask_csharp_non_code(strip_code_fence(code))
    match = re.search(
        r"\bclass\s+([A-Za-z_]\w*)\s*:\s*(?:UnityEngine\s*\.\s*)?MonoBehaviour\b", masked
    ) or re.search(r"\bclass\s+([A-Za-z_]\w*)", masked)
    return match.group(1) if match else None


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
    # TODO/placeholder words count anywhere outside strings (comments included). "..." counts in
    # code, or in a comment whose text starts with it ("// ... existing code ..."); sentence-final
    # ellipses in doc comments ("/// Waits for player...") and in dialogue strings are allowed.
    code_with_comments, _ = _mask_csharp_non_code(clean_code, keep_comments=True)
    has_placeholder_word = re.search(r"\b(TODO|placeholder)\b", code_with_comments, re.IGNORECASE)
    has_code_ellipsis = "..." in code_without_literals
    has_elided_comment = re.search(r"(//+|/\*)\s*(\.\.\.|…)", code_with_comments)
    if has_placeholder_word or has_code_ellipsis or has_elided_comment:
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
    from google.genai import types

    from gemini_client import generate_text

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

    return generate_text(
        prompt,
        types.GenerateContentConfig(
            system_instruction=system_instruction,
            temperature=0.1,
        ),
        api_key=api_key,
    )
