"""Convert v1 generation bundles to v2 documents (design-v2.md T5).

Accepts a saved or downloaded bundle (outputs/generations/{id}.json) or a bare v1 blueprint,
including shapes older v1 releases accepted: cycles, undeclared node states and an empty
next_node_id meaning "end the conversation". Nothing is silently invented or lost: whatever
cannot be carried over is listed in the report.

v1 set the NPC state implicitly by entering a node, so set_state effects are added with
normalize_state_transitions, which keeps that behaviour.
"""

import json
import math
import re
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from npcdoc.ids import assign_ids, assign_loc_keys, is_windows_reserved, normalize_id, shorten_id
from npcdoc.losses import ImportLoss
from npcdoc.models import (
    END_NODE_TEXT,
    ID_PATTERN,
    MAX_EFFECTS,
    MAX_NODES,
    MAX_OPTIONS_PER_NODE,
    NPC_ID_MAX,
    PROJECT_ID_MAX,
    ORDERING_OPERATORS,
    VARIABLE_KEY_PATTERN,
    NpcDocument,
    WorldSpec,
    parse_value,
)
from validation.graph import Finding
from validation.normalize import normalize_state_transitions
from validation.report import validate_npc


DEFAULT_PROJECT_ID = "prj_v1_import"

_MAX_CONDITIONS = 20
_MAX_LOSSES_PER_OPTION = 20
_MAX_VARIABLES = 200
_MAX_AMBIENT_LINES = 100
_MAX_AMBIENT_TEXT = 500
_DEFAULTS = {"bool": False, "int": 0, "float": 0.0, "string": ""}
_OPERATOR_ALIASES = {
    "==": "==", "=": "==", "eq": "==", "equals": "==",
    "!=": "!=", "ne": "!=",
    ">": ">", "gt": ">",
    ">=": ">=", "gte": ">=", "min": ">=",
    "<": "<", "lt": "<",
    "<=": "<=", "lte": "<=", "max": "<=",
}
_LEADING_OPERATOR_RE = re.compile(r"^\s*(==|!=|>=|<=|>|<|=)\s*(.*?)\s*$", re.DOTALL)
_EXPRESSION_RE = re.compile(r"^\s*([^\s<>=!]+)\s*(==|!=|>=|<=|>|<)\s*(.+?)\s*$", re.DOTALL)
_EXPRESSION_KEYS = {"condition", "expression", "expr", "requires"}
# Signs that a name or a text value is more than one comparison: logical operators,
# comparison characters, grouping or a range. Reading such text literally would silently change
# when the option opens, so it is reported as lost instead.
_COMPOUND_RE = re.compile(r"[<>=!()~&|]|\b(?:and|or)\b", re.IGNORECASE)
# The check is deliberately strict (design-v2.md 1.3.3), so the message says how to tell a
# false alarm from a real compound condition.
COMPOUND_REASON = (
    "compound or unsupported expression: 복합 조건인지 판단할 수 없음. "
    "평범한 값이면 조건을 다시 넣거나 확인 처리하세요."
)
_BONUS_TEXT_KEYS = ("dialogue_text", "dialogue", "text", "line")


def _encodable(text: str) -> str:
    """JSON input can carry unpaired surrogates, which cannot be encoded in a response or a
    file. Messages that quote the input go through this."""
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


class ConversionError(ValueError):
    """The input holds no v1 blueprint that can be turned into a v2 document."""

    def __init__(self, message: str) -> None:
        super().__init__(_encodable(message))


@dataclass(frozen=True)
class Conversion:
    document: NpcDocument
    # The vocabulary the document needs: derived from it, or the given WorldSpec extended.
    world_spec: WorldSpec
    # validate_npc report, with a "conversion" section describing what changed or was lost.
    report: dict
    # Store these with the NPC revision; see npcdoc/losses.py.
    import_losses: list[ImportLoss]


class _Log:
    def __init__(self) -> None:
        self.warnings: list[str] = []
        self.dropped: list[str] = []
        # (v1 node id, option position) -> [(original condition, reason)]
        self.losses: dict[tuple[str, int], list[tuple[str, str]]] = {}

    def warn(self, message: str) -> None:
        self.warnings.append(_encodable(message))

    def lose(self, node_id: str, position: int, original: str, reason: str) -> None:
        """A condition could not be carried over, so the option now opens more often."""
        reason = _encodable(reason)[:500]
        self.losses.setdefault((node_id, position), []).append((original, reason))
        self.warn(f"nodes.{node_id}.options.{position}: dropped condition {original}: {reason}")


def _show(value: Any) -> str:
    text = _encodable(json.dumps(value, ensure_ascii=False, default=str))
    return text if len(text) <= 200 else f"{text[:200]}..."


# --- Reading the input -----------------------------------------------------------------


def _load_json(text: str, what: str) -> Any:
    try:
        return json.loads(text)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ConversionError(f"{what} is not valid JSON") from exc


def _read_source(source: Any) -> tuple[dict, dict]:
    """Return (bundle, blueprint). A bare blueprint gives an empty bundle."""
    if isinstance(source, (str, bytes)):
        source = _load_json(source, "the input")
    if not isinstance(source, dict):
        raise ConversionError("the input must be a JSON object")
    if "dialogue_system" in source or "npc_profile" in source:
        return {}, source
    blueprint = source.get("blueprint")
    if isinstance(blueprint, str):
        blueprint = _load_json(blueprint, "the bundle's blueprint")
    if not isinstance(blueprint, dict) or not blueprint:
        raise ConversionError("the bundle has no blueprint (a failed generation cannot be converted)")
    return source, blueprint


def _object(value: Any, what: str) -> dict:
    if not isinstance(value, dict):
        raise ConversionError(f"{what} must be an object")
    return value


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


# --- Conditions ------------------------------------------------------------------------


def _typed(value: Any) -> tuple[str, str] | None:
    """(kind, value as a v2 string) for a v1 JSON value, or None if it has no v2 form."""
    if isinstance(value, bool):
        return "bool", "true" if value else "false"
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        kind = "int" if isinstance(value, int) else "float"
        try:
            text = str(value) if kind == "int" else format(Decimal(repr(value)), "f")
            parse_value(text, kind)
        except ValueError:
            return None
        return kind, text
    if isinstance(value, str):
        if value != _encodable(value):
            return None  # an unpaired surrogate cannot be stored, so this one condition is lost
        text = value.strip()
        if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
            quoted = text[1:-1]
            return ("string", quoted) if len(quoted) <= 500 else None
        if text.lower() in ("true", "false"):
            return "bool", text.lower()
        for kind in ("int", "float"):
            try:
                parse_value(text, kind)
            except ValueError:
                continue
            return kind, text
        return ("string", text) if text and len(text) <= 500 else None
    return None


def _parse_entry(key: str, value: Any, log: _Log, where: str) -> list[tuple[str, str, str, str]] | None:
    """Turn one required_conditions entry into [(variable, op, kind, value)], or None."""
    # The documented v1 shape: {"name": {"operator": ">=", "value": 50}}
    if isinstance(value, dict):
        operator_key = next((name for name in ("operator", "op") if name in value), None)
        if operator_key:
            if set(value) != {operator_key, "value"} or not isinstance(value[operator_key], str):
                return None
            pairs = [(value[operator_key], value["value"])]
        else:
            pairs = list(value.items())
        results = []
        for raw_operator, operand in pairs:
            operator = _OPERATOR_ALIASES.get(str(raw_operator).strip().lower())
            typed = _typed(operand)
            if operator is None or typed is None:
                return None
            results.append((key, operator, *typed))
        return results or None

    if isinstance(value, str):
        if key.strip().lower() in _EXPRESSION_KEYS:
            expression = _EXPRESSION_RE.match(value)
            if not expression:
                return None
            name, operator, operand = expression.groups()
            typed = _typed(operand)
            return [(name, operator, *typed)] if typed else None
        prefixed = _LEADING_OPERATOR_RE.match(value)
        if prefixed:
            typed = _typed(prefixed.group(2))
            return [(key, _OPERATOR_ALIASES[prefixed.group(1)], *typed)] if typed else None

    typed = _typed(value)
    if typed is None:
        return None
    if typed[0] in ("int", "float"):
        bound = re.match(r"^(min|max)_(.+)$", key.strip(), re.IGNORECASE)
        if bound:
            operator = ">=" if bound.group(1).lower() == "min" else "<="
            log.warn(f"{where}: read '{key}': {_show(value)} as {bound.group(2)} {operator} {typed[1]}")
            return [(bound.group(2), operator, *typed)]
        # v1 did not say how to compare. "==" is the literal reading and may be too strict.
        log.warn(f"{where}: assumed '==' for '{key}': {_show(value)}; check whether '>=' was meant")
    return [(key, "==", *typed)]


def _variable_key(raw: str, renamed: dict[str, str], log: _Log) -> str:
    name = raw.strip()
    if len(name) <= 128 and re.fullmatch(VARIABLE_KEY_PATTERN, name):
        return name
    if name not in renamed:
        # normalize_id adds a hash of the original, so different names stay different.
        key = normalize_id(name or "variable", "variable")
        if not re.match(r"[A-Za-z_]", key):
            key = normalize_id(f"v_{key}", "variable")
        renamed[name] = key
        log.warn(f"renamed variable '{name}' to '{key}'")
    return renamed[name]


def _collect_conditions(nodes: dict, log: _Log) -> dict[tuple[str, int], list[tuple]]:
    """{(node id, option position): [(variable, op, kind, value, where, original)]}"""
    renamed: dict[str, str] = {}
    collected: dict[tuple[str, int], list[tuple]] = {}
    for node_id, node in nodes.items():
        for position, option in enumerate(node["options"]):
            raw = option.get("required_conditions")
            where = f"nodes.{node_id}.options.{position}"
            if raw is None or raw == {}:
                continue
            if not isinstance(raw, dict):
                log.lose(node_id, position, _show(raw), "required_conditions is not an object")
                continue
            for key, value in raw.items():
                parsed = _parse_entry(str(key), value, log, where)
                original = _show({key: value})
                if parsed is None:
                    log.lose(node_id, position, original, "its meaning could not be determined")
                    continue
                if any(
                    _COMPOUND_RE.search(name) or (kind == "string" and _COMPOUND_RE.search(text))
                    for name, _, kind, text in parsed
                ):
                    log.lose(node_id, position, original, COMPOUND_REASON)
                    continue
                for name, operator, kind, text in parsed:
                    collected.setdefault((node_id, position), []).append(
                        (_variable_key(name, renamed, log), operator, kind, text, where, original)
                    )
    return collected


def _variable_types(collected: dict, base: WorldSpec | None, log: _Log) -> dict[str, str]:
    kinds: dict[str, set[str]] = {}
    for entries in collected.values():
        for name, _, kind, *_ in entries:
            kinds.setdefault(name, set()).add(kind)
    existing = base.variable_index() if base else {}
    types = {}
    for name, found in kinds.items():
        if name in existing:
            types[name] = existing[name].type
        elif len(found) == 1:
            types[name] = next(iter(found))
        elif found == {"int", "float"}:
            types[name] = "float"
        else:
            types[name] = "string"
            log.warn(f"variable '{name}' is used as {', '.join(sorted(found))}; declared as string")
    return types


def _apply_conditions(nodes: list[dict], order: list[str], collected: dict, types: dict, base, log: _Log):
    """Attach converted conditions to the v2 nodes and return the variables they use."""
    known = set(base.variable_index()) if base else set()
    new_variables: dict[str, str] = {}
    used: set[str] = set()
    converted = dropped = 0
    node_positions = {node_id: index for index, node_id in enumerate(order)}
    for (node_id, position), entries in collected.items():
        option = nodes[node_positions[node_id]]["options"][position]
        for name, operator, _, text, where, original in entries:
            kind = types[name]
            problem = None
            if operator in ORDERING_OPERATORS and kind not in ("int", "float"):
                problem = f"'{operator}' needs a number, but '{name}' is {kind}"
            else:
                try:
                    parse_value(text, kind)
                except ValueError:
                    problem = f"'{text}' is not a valid {kind} value for '{name}'"
            if problem is None and name not in known and name not in new_variables:
                if len(known) + len(new_variables) >= _MAX_VARIABLES:
                    problem = f"the project already has {_MAX_VARIABLES} variables"
            if problem is None and len(option["conditions"]) >= _MAX_CONDITIONS:
                problem = f"an option can hold {_MAX_CONDITIONS} conditions"
            if problem:
                log.lose(node_id, position, original, problem[:500])
                dropped += 1
                continue
            option["conditions"].append({"var": name, "op": operator, "value": text})
            converted += 1
            used.add(name)
            if name not in known:
                new_variables[name] = kind
    return new_variables, converted, dropped


# --- Dialogue, bonus lines and vocabulary ----------------------------------------------


def _read_nodes(blueprint: dict) -> tuple[str, dict]:
    dialogue = _object(blueprint.get("dialogue_system"), "dialogue_system")
    raw_nodes = _object(dialogue.get("nodes"), "dialogue_system.nodes")
    if not raw_nodes:
        raise ConversionError("dialogue_system.nodes is empty")
    # Checked before any other work: the v2 model would reject these anyway, but only after
    # the whole input had been converted.
    if len(raw_nodes) > MAX_NODES:
        raise ConversionError(f"the blueprint has {len(raw_nodes)} nodes; the limit is {MAX_NODES}")
    nodes = {}
    for node_id, node in raw_nodes.items():
        node = _object(node, f"node '{node_id}'")
        options = node.get("options")
        options = [] if options is None else options
        if not isinstance(options, list) or not all(isinstance(item, dict) for item in options):
            raise ConversionError(f"node '{node_id}' options must be a list of objects")
        if len(options) > MAX_OPTIONS_PER_NODE:
            raise ConversionError(
                f"node '{node_id}' has {len(options)} options; the limit is {MAX_OPTIONS_PER_NODE}"
            )
        nodes[str(node_id)] = {**node, "options": options}
    return _text(dialogue.get("root_node")), nodes


def _build_nodes(source: dict, log: _Log) -> tuple[list[dict], list[str], int]:
    """v2 node dicts in v1 order, their v1 ids, and how many end nodes had to be added."""
    taken = set(source)
    taken.update(_text(option.get("next_node_id")) for node in source.values() for option in node["options"])
    end_nodes: dict[str, str] = {}  # state -> id of the added end node
    nodes = []
    for node_id, node in source.items():
        state = node.get("state_context")
        options = []
        for position, option in enumerate(node["options"]):
            target = option.get("next_node_id")
            if target is None or (isinstance(target, str) and not target.strip()):
                # Older v1 used an empty target for "end the conversation"; v2 needs a node.
                end_key = _text(state)
                if end_key not in end_nodes:
                    end_id, number = "v1_end", 1
                    while end_id in taken:
                        number += 1
                        end_id = f"v1_end_{number}"
                    taken.add(end_id)
                    end_nodes[end_key] = end_id
                target = end_nodes[end_key]
                log.warn(
                    f"nodes.{node_id}.options.{position}: an empty next_node_id ended the conversation; "
                    f"it now points to the added node '{target}'"
                )
            options.append(
                {"id": "", "text": option.get("option_text"), "next_node_id": target, "conditions": []}
            )
        nodes.append(
            {
                "id": node_id,
                "speaker": node.get("speaker"),
                "state_context": state,
                "text": node.get("dialogue_text"),
                "is_end": not options,
                "options": options,
            }
        )
    for state, end_id in end_nodes.items():
        log.warn(f"added end node '{end_id}' with the placeholder line '{END_NODE_TEXT}'; edit or translate it")
        nodes.append(
            {"id": end_id, "speaker": "npc", "state_context": state, "text": END_NODE_TEXT, "is_end": True,
             "options": []}
        )
    return nodes, [*source, *end_nodes.values()], len(end_nodes)


def _bonus_text(item: Any) -> str:
    if isinstance(item, str):
        return item.strip()
    if isinstance(item, dict):
        for key in _BONUS_TEXT_KEYS:
            if _text(item.get(key)):
                return _text(item[key])
        strings = [value for value in item.values() if _text(value)]
        if len(strings) == 1:
            return strings[0].strip()
    return ""


def _ambient_lines(bonus: Any, log: _Log) -> list[dict]:
    if isinstance(bonus, str):
        # v1 kept the raw model text when it was not a JSON list.
        try:
            bonus = json.loads(bonus)
        except (json.JSONDecodeError, RecursionError):
            pass
    if isinstance(bonus, dict):
        lists = [value for value in bonus.values() if isinstance(value, list)]
        bonus = lists[0] if len(lists) == 1 else bonus
    if bonus is None or bonus == "" or bonus == []:
        return []
    if not isinstance(bonus, list):
        log.warn(f"bonus_assets: dropped, not a list of lines: {_show(bonus)}")
        return []
    lines = []
    for position, item in enumerate(bonus):
        text = _bonus_text(item)
        if not text:
            log.warn(f"bonus_assets.{position}: dropped, no single line of text: {_show(item)}")
        elif len(text) > _MAX_AMBIENT_TEXT:
            log.warn(f"bonus_assets.{position}: dropped, longer than {_MAX_AMBIENT_TEXT} characters")
        elif len(lines) >= _MAX_AMBIENT_LINES:
            log.warn(f"bonus_assets: dropped lines after the first {_MAX_AMBIENT_LINES}")
            break
        else:
            lines.append({"id": f"amb_{len(lines) + 1}", "text": text})
    return lines


def _unique(values: list) -> list[str]:
    return list(dict.fromkeys(value.strip() for value in values if _text(value)))


def _build_world_spec(
    profile: dict, nodes: list[dict], new_variables: dict, base: WorldSpec | None, project_id: str, log: _Log
) -> tuple[WorldSpec, dict]:
    declared = profile.get("base_states")
    states = _unique(declared if isinstance(declared, list) else [])
    if isinstance(declared, list) and len(states) != len(declared):
        log.warn("npc_profile.base_states had duplicate or empty entries; they were removed")
    if not states and base is None:
        states = _unique([node["state_context"] for node in nodes])
        log.warn("npc_profile.base_states is missing; the states were taken from the nodes")
    faction = _text(profile.get("faction"))
    variables = [
        {"key": key, "type": kind, "default": _DEFAULTS[kind]} for key, kind in new_variables.items()
    ]

    if base is None:
        added = {"states": states, "factions": [faction] if faction else [], "variables": list(new_variables)}
        data = {
            "schema_version": "2.0",
            "project_id": project_id,
            "states": states,
            "factions": added["factions"],
            "variables": variables,
        }
    else:
        added = {
            "states": [state for state in states if state not in base.states],
            # An empty faction list allows any faction; adding one would restrict other NPCs.
            "factions": [faction] if base.factions and faction and faction not in base.factions else [],
            "variables": list(new_variables),
        }
        data = base.model_dump()
        data["states"] += added["states"]
        data["factions"] += added["factions"]
        data["variables"] += variables
    return WorldSpec.model_validate(data), added


def _import_losses(document: NpcDocument, order: list[str], log: _Log) -> list[ImportLoss]:
    losses = []
    node_positions = {node_id: index for index, node_id in enumerate(order)}
    for (node_id, position), entries in log.losses.items():
        node = document.nodes[node_positions[node_id]]
        option = node.options[position]
        if len(entries) > _MAX_LOSSES_PER_OPTION:
            hidden = len(entries) - _MAX_LOSSES_PER_OPTION + 1
            entries = entries[: _MAX_LOSSES_PER_OPTION - 1]
            entries.append((f"{hidden} more conditions", "see the conversion warnings"))
        losses.extend(
            ImportLoss(
                location=f"nodes.{node.id}.options.{option.id}",
                node_id=node.id,
                option_id=option.id,
                condition=original,
                reason=reason,
                kept_conditions=option.conditions,
            )
            for original, reason in entries
        )
    return losses


def _file_name_id(kind: str, identifier: str, max_length: int, others, log: _Log) -> str:
    """Make a derived project_id or npc_id usable as a file name (design-v2.md 3.1)."""
    result = shorten_id(identifier, max_length)
    if result != identifier:
        log.warn(f"shortened {kind} '{identifier}' to '{result}' (limit {max_length} characters)")
    taken = {other.lower(): other for other in others}
    while is_windows_reserved(result) or taken.get(result.lower(), result) != result:
        renamed = shorten_id(f"{result}_npc", max_length)
        log.warn(
            f"renamed {kind} '{result}' to '{renamed}': it is reserved on Windows or differs from "
            "an existing id only in letter case"
        )
        result = renamed
    return result


# --- Conversion ------------------------------------------------------------------------


def convert_v1(
    source: Any,
    *,
    world_spec: WorldSpec | None = None,
    project_id: str = DEFAULT_PROJECT_ID,
    npc_id: str | None = None,
    existing_npc_ids: tuple[str, ...] | list[str] = (),
) -> Conversion:
    """Convert a v1 bundle or blueprint (dict or JSON text). With `world_spec`, the NPC is
    converted into that project and the returned spec is it plus whatever the NPC needs
    (see report["conversion"]["added_to_world_spec"]); existing variable types are kept.

    A derived npc_id or project_id that cannot be a file name (too long, reserved on Windows,
    or equal to one of `existing_npc_ids` except for case) is renamed with a warning. An
    explicit `npc_id` is used as given.

    The report may still list problems the converter does not repair, such as cycles. Raises
    ConversionError when no valid v2 document can be built."""
    bundle, blueprint = _read_source(source)
    log = _Log()
    profile = _object(blueprint.get("npc_profile"), "npc_profile")
    root, source_nodes = _read_nodes(blueprint)

    nodes, order, added_end_nodes = _build_nodes(source_nodes, log)
    collected = _collect_conditions(source_nodes, log)
    types = _variable_types(collected, world_spec, log)
    new_variables, converted, dropped = _apply_conditions(nodes, order, collected, types, world_spec, log)

    system_name = _text(profile.get("system_name"))
    if not npc_id:
        npc_id = _file_name_id(
            "npc_id", normalize_id(system_name or "npc", "npc"), NPC_ID_MAX, existing_npc_ids, log
        )
    if world_spec is None and re.fullmatch(ID_PATTERN, project_id):
        project_id = _file_name_id("project_id", project_id, PROJECT_ID_MAX, (), log)
    faction = _text(profile.get("faction"))
    tags = profile.get("personality_tags")
    raw = {
        "schema_version": "2.0",
        "npc_id": npc_id,
        "profile": {
            "system_name": system_name,
            "display_name": _text(profile.get("display_name")),
            "personality_tags": tags if isinstance(tags, list) else [],
            "faction": faction,
        },
        "root_node": root,
        "nodes": nodes,
        "ambient_lines": _ambient_lines(bundle.get("bonus_assets"), log),
    }
    try:
        spec, added = _build_world_spec(profile, nodes, new_variables, world_spec, project_id, log)
        document = assign_loc_keys(NpcDocument.model_validate(assign_ids(raw)))
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(part) for part in error['loc']) or 'document'}: {error['msg']}"
            for error in exc.errors()[:20]
        )
        raise ConversionError(f"the blueprint does not fit the v2 model: {details}") from exc

    for old_id, node in zip(order, document.nodes):
        if old_id != node.id:
            log.warn(f"renamed node '{old_id}' to '{node.id}'")

    normalized = normalize_state_transitions(document)

    dropped_fields = sorted(_encodable(str(name)) for name in set(blueprint) - {"npc_profile", "dialogue_system"})
    if bundle.get("code"):
        dropped_fields.append("code")
        log.warn("the v1 C# code was not converted; v2 uses the fixed Unity runtime")
    log.dropped = dropped_fields
    notes = [Finding("info", "dropped_field", "conversion", f"dropped: {name}") for name in dropped_fields]

    request = bundle.get("input")
    depth = request.get("max_dialogue_depth") if isinstance(request, dict) else None
    # An added end node is one level the v1 request did not count.
    max_depth = depth + (1 if added_end_nodes else 0) if isinstance(depth, int) and depth > 0 else None

    losses = _import_losses(normalized.document, order, log)
    report = validate_npc(
        normalized.document, spec, max_depth=max_depth, notes=notes + normalized.notes, import_losses=losses
    )

    node_map = normalized.document.node_map()
    unfixed = []
    for item in report["issue_details"]:
        if item["code"] != "state_mismatch":
            continue
        _, node_id, _, option_id = item["location"].split(".")
        option = next(choice for choice in node_map[node_id].options if choice.id == option_id)
        reason = "effect_limit" if len(option.effects) >= MAX_EFFECTS else "unknown"
        unfixed.append({"location": item["location"], "reason": reason})

    report["warnings"] = report["warnings"] + log.warnings
    report["conversion"] = {
        "source": "bundle" if bundle else "blueprint",
        "warnings": log.warnings,
        "dropped": log.dropped,
        "lost_game_logic": bool(losses),
        "auto_set_state": len(normalized.notes),
        "conditions_converted": converted,
        "conditions_dropped": dropped,
        "added_end_nodes": added_end_nodes,
        "unfixed_state_mismatches": unfixed,
        "added_to_world_spec": added,
    }
    return Conversion(normalized.document, spec, report, losses)


def convert_v1_file(path: Path, **options: Any) -> Conversion:
    """Convert a saved bundle such as outputs/generations/{generation_id}.json."""
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConversionError("the file cannot be read as UTF-8 text") from exc
    return convert_v1(text, **options)
