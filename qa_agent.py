import json
import re
from typing import Any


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


def _literal_end(code: str, start: int) -> tuple[int, str] | None:
    """If a comment or string/char literal starts at `start`, return (end_index, kind)."""
    n = len(code)
    if code.startswith("//", start):
        newline = code.find("\n", start)
        return (n if newline == -1 else newline), "comment"
    if code.startswith("/*", start):
        close = code.find("*/", start + 2)
        return (n if close == -1 else close + 2), "comment"

    prefix_len = 0
    while prefix_len < 2 and start + prefix_len < n and code[start + prefix_len] in "$@":
        prefix_len += 1
    quote = start + prefix_len
    if quote < n and code[quote] == '"':
        prefix = code[start:quote]
        if len(set(prefix)) != len(prefix):  # "$$" / "@@" are not valid prefixes here
            return None
        return _string_end(code, quote + 1, verbatim="@" in prefix, interpolated="$" in prefix), "string"

    if code[start] == "'":
        j = start + 1
        if j < n and code[j] == "\\":
            j += 2
        else:
            j += 1
        if j < n and code[j] == "'":
            return j + 1, "string"
    return None


def _string_end(code: str, j: int, verbatim: bool, interpolated: bool) -> int:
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
                return j + 1
        else:
            if char == "\\":
                j += 2
                continue
            if char == '"':
                return j + 1
            if char == "\n":  # unterminated regular string
                return j
        j += 1
    return n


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


def _strip_literals(code: str, keep_comments: bool) -> str:
    """Blank out string/char literals (and optionally comments) so that dialogue text such as
    "그건... 잊혀진 기록이야" or ":)" does not trigger placeholder or delimiter checks.
    Interpolated strings are replaced whole, including their holes."""
    out: list[str] = []
    i = 0
    n = len(code)
    while i < n:
        literal = _literal_end(code, i)
        if literal:
            end, kind = literal
            if kind == "comment":
                out.append(code[i:end] if keep_comments else " ")
            else:
                out.append('""')
            i = end
            continue
        out.append(code[i])
        i += 1
    return "".join(out)


def _parse_json(value: str) -> tuple[dict[str, Any] | None, str | None]:
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        return None, f"Blueprint JSON parsing failed: {exc.msg} at line {exc.lineno}, column {exc.colno}."

    if not isinstance(parsed, dict):
        return None, "Blueprint root must be a JSON object."
    return parsed, None


def _balanced_delimiters(code: str) -> list[str]:
    issues = []
    pairs = {"{": "}", "(": ")", "[": "]"}
    counts = {char: code.count(char) for char in "{}()[]"}

    for opener, closer in pairs.items():
        if counts[opener] != counts[closer]:
            issues.append(
                f"Unbalanced delimiters: found {counts[opener]} '{opener}' and {counts[closer]} '{closer}'."
            )
    return issues


def _validate_blueprint(blueprint: dict[str, Any]) -> list[str]:
    issues = []
    profile = blueprint.get("npc_profile")
    dialogue = blueprint.get("dialogue_system")
    sandbox = blueprint.get("runtime_simulation_sandbox")

    if not isinstance(profile, dict):
        issues.append("Missing or invalid npc_profile object.")
        profile = {}
    if not isinstance(dialogue, dict):
        issues.append("Missing or invalid dialogue_system object.")
        dialogue = {}
    if not isinstance(sandbox, dict):
        issues.append("Missing or invalid runtime_simulation_sandbox object.")
        sandbox = {}

    base_states = profile.get("base_states", [])
    if not isinstance(base_states, list) or not base_states:
        issues.append("npc_profile.base_states must be a non-empty list.")
        base_states = []

    nodes = dialogue.get("nodes", {})
    root_node = dialogue.get("root_node")
    if not isinstance(nodes, dict) or not nodes:
        issues.append("dialogue_system.nodes must be a non-empty object.")
        nodes = {}
    if not isinstance(root_node, str) or root_node not in nodes:
        issues.append("dialogue_system.root_node must point to an existing node id.")

    for node_id, node in nodes.items():
        if not isinstance(node, dict):
            issues.append(f"Node '{node_id}' must be an object.")
            continue

        state_context = node.get("state_context")
        if base_states and state_context not in base_states:
            issues.append(f"Node '{node_id}' uses unknown state_context '{state_context}'.")

        options = node.get("options", [])
        if not isinstance(options, list):
            issues.append(f"Node '{node_id}' options must be a list.")
            continue

        for index, option in enumerate(options):
            if not isinstance(option, dict):
                issues.append(f"Node '{node_id}' option {index} must be an object.")
                continue

            next_node_id = option.get("next_node_id")
            if next_node_id and next_node_id not in nodes:
                issues.append(f"Node '{node_id}' option {index} points to missing node '{next_node_id}'.")

    conversations = sandbox.get("agent_conversations", [])
    if not isinstance(conversations, list) or len(conversations) < 3:
        issues.append("runtime_simulation_sandbox.agent_conversations must include at least 3 turns.")

    return issues


def _validate_code(code: str) -> list[str]:
    issues = []
    clean_code = strip_code_fence(code)

    if not clean_code:
        return ["Generated C# code is empty."]

    code_without_strings = _strip_literals(clean_code, keep_comments=True)
    code_only = _strip_literals(clean_code, keep_comments=False)

    issues.extend(_balanced_delimiters(code_only))

    required_patterns = {
        "UnityEngine import": r"\busing\s+UnityEngine\s*;",
        "class declaration": r"\b(public\s+)?class\s+\w+",
        "MonoBehaviour inheritance": r":\s*MonoBehaviour\b",
        "enum state machine": r"\benum\s+\w+",
        "StartDialogue method": r"\bStartDialogue\s*\(",
        "ChooseOption method": r"\bChooseOption\s*\(\s*int\s+\w+",
        "condition checker": r"\b(CheckCondition|EvaluateCondition|MeetsCondition)\s*\(",
    }
    for label, pattern in required_patterns.items():
        if not re.search(pattern, code_only):
            issues.append(f"Missing {label} in generated C# code.")

    # TODO/placeholder words count anywhere outside strings (comments included). "..." counts
    # only as code or as a comment that is nothing but an ellipsis ("// ..."), so ordinary doc
    # comments like "/// Waits for player..." are not flagged.
    has_placeholder_word = re.search(r"\b(TODO|placeholder)\b", code_without_strings, re.IGNORECASE)
    has_code_ellipsis = "..." in code_only
    has_ellipsis_comment = re.search(r"(//+|/\*)\s*(\.\.\.|…)\s*(\*/)?\s*$", code_without_strings, re.MULTILINE)
    if has_placeholder_word or has_code_ellipsis or has_ellipsis_comment:
        issues.append("Generated C# code contains placeholder text.")

    return issues


def _severity_for_issue(issue: str) -> str:
    lower = issue.lower()
    if any(token in lower for token in ("parsing failed", "root must", "missing or invalid", "empty")):
        return "critical"
    if any(token in lower for token in ("missing", "unbalanced", "points to missing", "unknown state_context")):
        return "major"
    return "minor"


def _group_issues_by_severity(issues: list[str]) -> dict[str, list[str]]:
    grouped = {"critical": [], "major": [], "minor": []}
    for issue in issues:
        grouped[_severity_for_issue(issue)].append(issue)
    return grouped


def run_qa_agent(blueprint_json_str: str, code: str, attempt: int = 1) -> dict[str, Any]:
    issues = []
    schema_valid = True
    dialogue_tree_valid = True
    unity_code_valid = True

    blueprint, parse_error = _parse_json(blueprint_json_str)
    if parse_error:
        issues.append(parse_error)
        schema_valid = False
        dialogue_tree_valid = False
    elif blueprint is not None:
        blueprint_issues = _validate_blueprint(blueprint)
        issues.extend(blueprint_issues)
        schema_valid = not any(
            issue.startswith("Missing or invalid")
            or issue.startswith("Blueprint")
            or "must be a JSON object" in issue
            for issue in blueprint_issues
        )
        dialogue_tree_valid = not any("dialogue_system" in issue or issue.startswith("Node ") for issue in blueprint_issues)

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
        production_readiness = "READY"

    return {
        "agent": "qa_agent",
        "attempt": attempt,
        "status": "PASSED" if not issues else "FAILED",
        "issue_count": len(issues),
        "issues": issues,
        "overall_score": overall_score,
        "schema_valid": schema_valid,
        "dialogue_tree_valid": dialogue_tree_valid,
        "unity_code_valid": unity_code_valid,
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
        "Repair the generated Unity C# FSM controller so it satisfies the QA report. "
        "Preserve the NPC behavior from the JSON blueprint and produce production-ready code.\n\n"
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
