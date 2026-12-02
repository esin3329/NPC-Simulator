"""Rules about meaning: WorldSpec references, endings, options that can never open, and text lint."""

import math

from npcdoc.models import (
    BUILTIN_ACTIONS,
    END_NODE_TEXT,
    REQUIRED_EFFECT_FIELDS,
    Condition,
    Node,
    NpcDocument,
    Option,
    Variable,
    WorldSpec,
    find_reference_problems,
    parse_value,
)
from validation.graph import Finding


DEFAULT_MAX_LINE_LENGTH = 300
_INT_MIN, _INT_MAX = -(2**31), 2**31 - 1


def check_references(document: NpcDocument, world_spec: WorldSpec) -> list[Finding]:
    return [
        Finding("critical", problem.code, problem.location, problem.message)
        for problem in find_reference_problems(document, world_spec)
    ]


def check_endings(document: NpcDocument) -> list[Finding]:
    findings = []
    for node in document.nodes:
        if not node.options and not node.is_end:
            findings.append(
                Finding("major", "dead_end", f"nodes.{node.id}", "has no options but is not marked is_end")
            )
        elif node.options and node.is_end:
            findings.append(
                Finding("major", "end_with_options", f"nodes.{node.id}", "is marked is_end but still has options")
            )
    return findings


# --- Options that can never open -------------------------------------------------------


def _numeric_satisfiable(tests: list[tuple[str, float]], is_int: bool) -> bool:
    equal = {value for op, value in tests if op == "=="}
    excluded = {value for op, value in tests if op == "!="}
    low, low_open = (_INT_MIN if is_int else -math.inf), False
    high, high_open = (_INT_MAX if is_int else math.inf), False
    for op, value in tests:
        if op in (">", ">="):
            bound, is_open = (value + 1, False) if is_int and op == ">" else (value, op == ">")
            if bound > low or (bound == low and is_open):
                low, low_open = bound, is_open
        elif op in ("<", "<="):
            bound, is_open = (value - 1, False) if is_int and op == "<" else (value, op == "<")
            if bound < high or (bound == high and is_open):
                high, high_open = bound, is_open

    def in_range(value) -> bool:
        above = value > low if low_open else value >= low
        below = value < high if high_open else value <= high
        return above and below

    if equal:
        value = next(iter(equal))
        return len(equal) == 1 and value not in excluded and in_range(value)
    if low > high:
        return False
    if low == high:
        return in_range(low) and low not in excluded
    if is_int:
        # Only finitely many values are excluded, so a wide enough range always has one left.
        if high - low + 1 > len(excluded):
            return True
        return any(value not in excluded for value in range(low, high + 1))
    return True


def conditions_satisfiable(conditions: list[Condition], variables: dict[str, Variable]) -> bool:
    """Can any variable values satisfy all conditions at once? The game may set variables to
    anything, so only contradictions count. Invalid conditions are reported elsewhere."""
    by_variable: dict[str, list] = {}
    for condition in conditions:
        variable = variables.get(condition.var)
        if variable is None:
            continue
        try:
            value = parse_value(condition.value, variable.type)
        except ValueError:
            continue
        by_variable.setdefault(variable.key, []).append((condition.op, value))

    for key, tests in by_variable.items():
        kind = variables[key].type
        if kind in ("int", "float"):
            if not _numeric_satisfiable(tests, kind == "int"):
                return False
            continue
        if any(op not in ("==", "!=") for op, _ in tests):
            continue
        equal = {value for op, value in tests if op == "=="}
        excluded = {value for op, value in tests if op == "!="}
        if len(equal) > 1 or equal & excluded:
            return False
        if kind == "bool" and excluded == {True, False}:
            return False
    return True


def state_after(node: Node, option: Option) -> str:
    """The NPC state after choosing `option` at `node`: the last set_state wins. A node is only
    open in its state_context, so without set_state the state stays that of the node."""
    state = node.state_context
    for effect in option.effects:
        if effect.action == "set_state" and effect.state:
            state = effect.state
    return state


def has_project_action(option: Option) -> bool:
    known = set(BUILTIN_ACTIONS) | set(REQUIRED_EFFECT_FIELDS)
    return any(effect.action not in known for effect in option.effects)


def check_openable(document: NpcDocument, world_spec: WorldSpec) -> tuple[list[Finding], list[Finding]]:
    """Return (issues, warnings) about options and a root that can never open."""
    nodes = document.node_map()
    variables = world_spec.variable_index()
    issues, warnings = [], []

    root = nodes.get(document.root_node)
    initial = document.initial_state()
    if root is not None and initial != root.state_context:
        issues.append(
            Finding(
                "major",
                "root_never_opens",
                "profile.initial_state",
                f"the NPC starts in '{initial}' but the root node opens only in '{root.state_context}'",
            )
        )

    for node in document.nodes:
        for option in node.options:
            location = f"nodes.{node.id}.options.{option.id}"
            if not conditions_satisfiable(option.conditions, variables):
                issues.append(
                    Finding("major", "contradictory_conditions", location, "its conditions can never all be true")
                )
            target = nodes.get(option.next_node_id)
            resulting = state_after(node, option)
            if target is None or target.state_context == resulting:
                continue
            message = (
                f"leaves the NPC in '{resulting}', but node '{target.id}' opens only in "
                f"'{target.state_context}'; add a set_state effect"
            )
            if has_project_action(option):
                # Game code runs project actions and may change the state itself.
                warnings.append(Finding("minor", "state_depends_on_action", location, message))
            else:
                issues.append(Finding("major", "state_mismatch", location, message))
    return issues, warnings


# --- Text lint -------------------------------------------------------------------------


def check_lint(document: NpcDocument, max_line_length: int = DEFAULT_MAX_LINE_LENGTH) -> list[Finding]:
    """Long lines, placeholder text and duplicate loc keys. Empty text is already rejected by
    the model."""
    entries = []  # (location, text, loc_key)
    for node in document.nodes:
        entries.append((f"nodes.{node.id}", node.text, node.loc_key))
        entries.extend(
            (f"nodes.{node.id}.options.{option.id}", option.text, option.loc_key) for option in node.options
        )
    entries.extend((f"ambient_lines.{line.id}", line.text, line.loc_key) for line in document.ambient_lines)

    findings = [
        Finding("minor", "placeholder_line", f"nodes.{node.id}", f"still has the placeholder text '{END_NODE_TEXT}'")
        for node in document.nodes
        if node.text == END_NODE_TEXT
    ]
    first_use: dict[str, str] = {}
    for location, text, loc_key in entries:
        if len(text) > max_line_length:
            findings.append(
                Finding("minor", "long_line", location, f"text has {len(text)} characters (limit {max_line_length})")
            )
        if loc_key is None:
            continue
        if loc_key in first_use:
            findings.append(
                Finding("major", "duplicate_loc_key", location, f"loc_key '{loc_key}' is also used by {first_use[loc_key]}")
            )
        else:
            first_use[loc_key] = location
    return findings
