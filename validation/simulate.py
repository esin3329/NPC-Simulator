"""Walk the dialogue graph with concrete variable values (replaces v1's model-written logs).

Every available option is explored. A configuration is (node, NPC state, values of the
variables that some condition reads). Variables nothing reads cannot change which options
open, so leaving them out gives the same result with far fewer configurations. Identical
configurations are visited once, and limits keep large documents from running away.
"""

import operator

from npcdoc.models import NpcDocument, WorldSpec, find_reference_problems, parse_value
from validation.graph import find_cycle
from validation.rules import state_after


MAX_CONFIGURATIONS = 10_000
MAX_TRANSITIONS = 100_000
# Largest integer the dashboard (JavaScript) can represent exactly.
MAX_REPORTED_PATHS = 2**53 - 1

_OPERATORS = {
    "==": operator.eq,
    "!=": operator.ne,
    ">": operator.gt,
    ">=": operator.ge,
    "<": operator.lt,
    "<=": operator.le,
}


def _skipped(name: str, reason: str) -> dict:
    return {"scenario": name, "status": "skipped", "reason": reason}


def simulate(
    document: NpcDocument,
    world_spec: WorldSpec,
    variables: dict[str, str] | None = None,
    name: str = "default",
    max_configurations: int = MAX_CONFIGURATIONS,
    max_transitions: int = MAX_TRANSITIONS,
) -> dict:
    """Explore every path with the WorldSpec defaults, overridden by `variables` (strings,
    like condition values).

    Exploration stops, with truncated set, after `max_configurations` states or
    `max_transitions` option evaluations. The second is checked between states, so it can be
    passed by the options of one node."""
    if max_configurations < 1 or max_transitions < 1:
        raise ValueError("simulation limits must be at least 1")
    nodes = document.node_map()
    if document.root_node not in nodes:
        return _skipped(name, "the root node does not exist")
    if find_reference_problems(document, world_spec):
        return _skipped(name, "the document has references the WorldSpec does not allow")
    if find_cycle(nodes):
        return _skipped(name, "the dialogue graph has a cycle")

    types = {variable.key: variable.type for variable in world_spec.variables}
    values = {
        variable.key: float(variable.default) if variable.type == "float" else variable.default
        for variable in world_spec.variables
    }
    for key, raw in (variables or {}).items():
        if key not in types:
            return _skipped(name, f"scenario sets undeclared variable '{key}'")
        try:
            values[key] = parse_value(str(raw), types[key])
        except ValueError as exc:
            return _skipped(name, f"scenario variable '{key}': {exc}")

    read_keys = sorted(
        {condition.var for node in document.nodes for option in node.options for condition in option.conditions}
    )
    index = {key: position for position, key in enumerate(read_keys)}
    start = (document.root_node, document.initial_state(), tuple(values[key] for key in read_keys))
    result = {
        "scenario": name,
        "status": "ok",
        "variables": values,
        "truncated": False,
        "path_count": 0,
        "path_count_capped": False,
        "max_depth": 0,
        "visited_nodes": [],
        "unvisited_nodes": list(nodes),
        "ending_nodes": [],
        "stuck_nodes": [],
        "state_transitions": [],
    }
    if nodes[document.root_node].state_context != start[1]:
        result["reason"] = "the root node does not open in the initial state"
        return result

    visited: dict[str, None] = {}
    endings: dict[str, None] = {}
    stuck: dict[str, None] = {}
    transitions: dict[tuple, None] = {}
    transition_count = 0

    def children(configuration):
        """Configurations reachable in one choice, one entry per available option."""
        nonlocal transition_count
        node_id, state, current = configuration
        node = nodes[node_id]
        found = []
        for option in node.options:
            transition_count += 1
            target = nodes.get(option.next_node_id)
            if target is None or not all(
                _OPERATORS[condition.op](
                    current[index[condition.var]], parse_value(condition.value, types[condition.var])
                )
                for condition in option.conditions
            ):
                continue
            new_state = state_after(node, option)
            if target.state_context != new_state:
                continue
            updated = current
            for effect in option.effects:
                if effect.action == "set_variable" and effect.key in index:
                    position = index[effect.key]
                    value = parse_value(effect.value, types[effect.key])
                    updated = updated[:position] + (value,) + updated[position + 1:]
            if new_state != state:
                transitions[(state, new_state, node_id, option.id)] = None
            found.append((target.id, new_state, updated))
        visited[node_id] = None
        if not found:
            (endings if node.is_end else stuck)[node_id] = None
        return found

    # Post-order walk. `totals` maps a finished configuration to (paths, longest path in nodes).
    totals: dict[tuple, tuple[int, int]] = {}

    def frame(configuration):
        found = children(configuration)
        # The iterator remembers its position, so each child is looked at once.
        return configuration, found, iter(found)

    stack = [frame(start)]
    expanded = 1
    while stack:
        configuration, found, remaining = stack[-1]
        pending = next((child for child in remaining if child not in totals), None)
        if pending is not None:
            if expanded >= max_configurations or transition_count >= max_transitions:
                result["truncated"] = True
                break
            expanded += 1
            stack.append(frame(pending))
            continue
        stack.pop()
        if found:
            totals[configuration] = (
                sum(totals[child][0] for child in found),
                1 + max(totals[child][1] for child in found),
            )
        else:
            totals[configuration] = (1, 1)

    if result["truncated"]:
        # Partial counts would mislead, so only what was actually seen is reported.
        result["path_count"] = None
        result["max_depth"] = None
    else:
        paths, result["max_depth"] = totals[start]
        result["path_count"] = min(paths, MAX_REPORTED_PATHS)
        result["path_count_capped"] = paths > MAX_REPORTED_PATHS
    result["visited_nodes"] = [node_id for node_id in nodes if node_id in visited]
    result["unvisited_nodes"] = [node_id for node_id in nodes if node_id not in visited]
    result["ending_nodes"] = [node_id for node_id in nodes if node_id in endings]
    result["stuck_nodes"] = [node_id for node_id in nodes if node_id in stuck]
    result["state_transitions"] = [
        {"from": before, "to": after, "node_id": node_id, "option_id": option_id}
        for before, after, node_id, option_id in sorted(transitions)
    ]
    return result
