"""Gemini response_schema for the part of an NPC document the model writes (design-v2.md T1b).

The server sets schema_version, npc_id and loc keys, so they are not in the schema. Only
keywords Gemini is documented to enforce are used: type, enum, required, minItems, maxItems.
Length limits (minLength, maxLength) are ignored by Gemini, so the Pydantic models check them.
anyOf, additionalProperties and $ref are left out, and objects nest four levels deep.

This lives apart from npcdoc/models.py so that it can change with the measurements (T0)
without touching the stored document format.
"""

from typing import Any

from npcdoc.models import (
    BUILTIN_ACTIONS,
    MAX_EFFECTS,
    MAX_NODES,
    MAX_OPTIONS_PER_NODE,
    WorldSpec,
)


# Generation limits, well below what the document model accepts.
DEFAULT_MAX_NODES = 12
DEFAULT_MAX_OPTIONS = 4
DEFAULT_MAX_CONDITIONS = 3
DEFAULT_MAX_EFFECTS = 4
_CONDITION_OPERATORS = ["==", "!=", ">", ">=", "<", "<="]


def _string(**extra: Any) -> dict:
    return {"type": "STRING", **extra}


def _enum(values: list[str]) -> dict:
    return _string(enum=list(values))


def _object(properties: dict, required: list[str]) -> dict:
    return {"type": "OBJECT", "properties": properties, "required": required}


def _array(items: dict, max_items: int, min_items: int = 0) -> dict:
    schema = {"type": "ARRAY", "items": items, "maxItems": max_items}
    if min_items:
        schema["minItems"] = min_items
    return schema


def npc_response_schema(
    world_spec: WorldSpec,
    *,
    max_nodes: int = DEFAULT_MAX_NODES,
    max_options: int = DEFAULT_MAX_OPTIONS,
    max_conditions: int = DEFAULT_MAX_CONDITIONS,
    max_effects: int = DEFAULT_MAX_EFFECTS,
) -> dict:
    """The schema for one new NPC in `world_spec`'s project.

    Names the WorldSpec declares become enums, so the model cannot invent states, variables,
    actions or factions. Without variables, options have no conditions and set_variable is
    not offered."""
    limits = {
        "max_nodes": (max_nodes, MAX_NODES),
        "max_options": (max_options, MAX_OPTIONS_PER_NODE),
        "max_conditions": (max_conditions, 20),
        "max_effects": (max_effects, MAX_EFFECTS),
    }
    for name, (value, ceiling) in limits.items():
        if not 1 <= value <= ceiling:
            raise ValueError(f"{name} must be between 1 and {ceiling}")

    states = _enum(world_spec.states)
    variables = [variable.key for variable in world_spec.variables]
    actions = [
        action for action in BUILTIN_ACTIONS if action != "set_variable" or variables
    ] + [action for action in world_spec.actions if action not in BUILTIN_ACTIONS]

    effect = _object(
        {
            "action": _enum(actions),
            # Not an enum: set_variable uses a variable key, start_quest a quest id.
            "key": _string(),
            "value": _string(),
            "state": states,
            "item_id": _string(),
        },
        ["action"],
    )
    option_properties = {"id": _string(), "text": _string(), "next_node_id": _string()}
    if variables:
        condition = _object(
            {"var": _enum(variables), "op": _enum(_CONDITION_OPERATORS), "value": _string()},
            ["var", "op", "value"],
        )
        option_properties["conditions"] = _array(condition, max_conditions)
    option_properties["effects"] = _array(effect, max_effects)
    option = _object(option_properties, list(option_properties))

    node = _object(
        {
            "id": _string(),
            "speaker": _string(),
            "state_context": states,
            "text": _string(),
            "is_end": {"type": "BOOLEAN"},
            "options": _array(option, max_options),
        },
        ["id", "speaker", "state_context", "text", "is_end", "options"],
    )
    profile = _object(
        {
            "system_name": _string(),
            "display_name": _string(),
            "personality_tags": _array(_string(), 8),
            "faction": _enum(world_spec.factions) if world_spec.factions else _string(),
        },
        ["system_name", "display_name", "personality_tags", "faction"],
    )
    return _object(
        {"profile": profile, "root_node": _string(), "nodes": _array(node, max_nodes, min_items=1)},
        ["profile", "root_node", "nodes"],
    )


def object_depth(schema: dict) -> int:
    """How many objects are nested inside each other, the root included."""
    if schema.get("type") == "ARRAY":
        return object_depth(schema["items"])
    if schema.get("type") != "OBJECT":
        return 0
    return 1 + max((object_depth(child) for child in schema.get("properties", {}).values()), default=0)
