"""Gemini response_schema for the part of an NPC document the model writes (design-v2.md T1b).

The server sets schema_version, npc_id and loc keys, so they are not in the schema. Only
keywords Gemini is documented to enforce are used: type, enum, required and, on the top-level
`nodes` array only, minItems. Length limits (minLength, maxLength) are ignored by Gemini, so
the Pydantic models check them. anyOf, additionalProperties and $ref are left out, and
objects nest four levels deep.

No array has a maxItems. gemini-3.5-flash-lite answered 400 ("too many states") to a schema
with a single one (T0, design-v2.md 1.3 5-1). How much one generation should write is the
GENERATION BUDGET below. The prompt states it and the server checks it softly after the fact
(agents/generate.py); only the document limits in npcdoc/models.py are hard.

Enum values count against the same serving limit, so a World Spec with many names would make
the schema too large again. When the enum values exceed a baseline, whole enums are turned
into plain strings, biggest first, and the prompt lists the allowed values instead. The server
checks references either way (validation.rules.check_references).

This lives apart from npcdoc/models.py so that it can change with the measurements (T0)
without touching the stored document format.
"""

from dataclasses import dataclass
from typing import Any, NamedTuple

from npcdoc.models import (
    BUILTIN_ACTIONS,
    MAX_EFFECTS,
    MAX_NODES,
    MAX_OPTIONS_PER_NODE,
    WorldSpec,
)


# Generation budget: what one generation should stay within, well below what the document
# model accepts. The prompt and the budget check read these values, so they cannot disagree.
DEFAULT_MAX_NODES = 12
DEFAULT_MAX_OPTIONS = 4
DEFAULT_MAX_CONDITIONS = 3
DEFAULT_MAX_EFFECTS = 4
DEFAULT_MAX_TAGS = 8
# The document limits that are not constants in npcdoc/models.py (see Option and Profile there).
_DOCUMENT_MAX_CONDITIONS = 20
_DOCUMENT_MAX_TAGS = 50

# Most enum values (states, variable keys, factions, actions) the schema may hold before whole
# enums are turned into strings. Set from the 2026-12-03 T0 live measurement: a World Spec at
# the document maximum (50 states, 200 variables, 100 actions, 100 factions, plus 2 built-in
# actions = 452 enum values) was accepted 6/6 with HTTP 200 and no enum violations, so 500
# covers every legal World Spec. DEMOTION_ORDER only applies above it, or when the caller (or
# V2_SCHEMA_ENUM_BASELINE) sets a lower value.
DEFAULT_ENUM_BASELINE = 500
# Biggest first: a project has far more variable keys than states.
DEMOTION_ORDER = ("variables", "factions", "actions", "states")
_CONDITION_OPERATORS = ["==", "!=", ">", ">=", "<", "<="]


@dataclass(frozen=True)
class GenerationBudget:
    """How much one generated NPC should contain. A soft target, not a limit."""

    nodes: int = DEFAULT_MAX_NODES
    options: int = DEFAULT_MAX_OPTIONS
    conditions: int = DEFAULT_MAX_CONDITIONS
    effects: int = DEFAULT_MAX_EFFECTS
    tags: int = DEFAULT_MAX_TAGS

    def __post_init__(self) -> None:
        ceilings = {
            "nodes": MAX_NODES,
            "options": MAX_OPTIONS_PER_NODE,
            "conditions": _DOCUMENT_MAX_CONDITIONS,
            "effects": MAX_EFFECTS,
            "tags": _DOCUMENT_MAX_TAGS,
        }
        for name, ceiling in ceilings.items():
            if not 1 <= getattr(self, name) <= ceiling:
                raise ValueError(f"budget {name} must be between 1 and {ceiling}")


DEFAULT_BUDGET = GenerationBudget()


class SchemaBuild(NamedTuple):
    schema: dict
    # Which vocabularies lost their enum, in DEMOTION_ORDER: "variables", "factions",
    # "actions" or "states". Record it in the generation metrics.
    demoted: tuple[str, ...]
    # For each demoted vocabulary, the values the prompt has to list.
    allowed: dict[str, list[str]]


def _string(**extra: Any) -> dict:
    return {"type": "STRING", **extra}


def _enum(values: list[str]) -> dict:
    return _string(enum=list(values))


def _object(properties: dict, required: list[str]) -> dict:
    return {"type": "OBJECT", "properties": properties, "required": required}


def _array(items: dict, min_items: int = 0) -> dict:
    schema = {"type": "ARRAY", "items": items}
    if min_items:
        schema["minItems"] = min_items
    return schema


def _vocabularies(world_spec: WorldSpec) -> dict[str, list[str]]:
    variables = [variable.key for variable in world_spec.variables]
    actions = [
        action for action in BUILTIN_ACTIONS if action != "set_variable" or variables
    ] + [action for action in world_spec.actions if action not in BUILTIN_ACTIONS]
    return {
        "variables": variables,
        "factions": list(world_spec.factions),
        "actions": actions,
        "states": list(world_spec.states),
    }


def choose_demotions(vocabularies: dict[str, list[str]], baseline: int) -> tuple[str, ...]:
    """Which vocabularies to turn from enums into strings so that the rest hold at most
    `baseline` values. Whole vocabularies go, in DEMOTION_ORDER, until the total fits.
    Empty ones are skipped: they have no enum to lose."""
    total = sum(len(values) for values in vocabularies.values())
    demoted = []
    for name in DEMOTION_ORDER:
        if total <= baseline:
            break
        if vocabularies[name]:
            demoted.append(name)
            total -= len(vocabularies[name])
    return tuple(demoted)


def build_npc_schema(world_spec: WorldSpec, *, enum_baseline: int = DEFAULT_ENUM_BASELINE) -> SchemaBuild:
    """The schema for one new NPC in `world_spec`'s project, and what had to be demoted.

    Names the WorldSpec declares become enums, so the model cannot invent states, variables,
    actions or factions, unless there are so many that the schema would be too big (see
    choose_demotions). Without variables, options have no conditions and set_variable is
    not offered."""
    if enum_baseline < 0:
        raise ValueError("enum_baseline must not be negative")
    vocabularies = _vocabularies(world_spec)
    demoted = choose_demotions(vocabularies, enum_baseline)

    def names(kind: str) -> dict:
        return _string() if kind in demoted or not vocabularies[kind] else _enum(vocabularies[kind])

    states = names("states")
    effect = _object(
        {
            "action": names("actions"),
            # Not an enum: set_variable uses a variable key, start_quest a quest id.
            "key": _string(),
            "value": _string(),
            "state": states,
            "item_id": _string(),
        },
        ["action"],
    )
    option_properties = {"id": _string(), "text": _string(), "next_node_id": _string()}
    if vocabularies["variables"]:
        condition = _object(
            {"var": names("variables"), "op": _enum(_CONDITION_OPERATORS), "value": _string()},
            ["var", "op", "value"],
        )
        option_properties["conditions"] = _array(condition)
    option_properties["effects"] = _array(effect)
    option = _object(option_properties, list(option_properties))

    node = _object(
        {
            "id": _string(),
            "speaker": _string(),
            "state_context": states,
            "text": _string(),
            "is_end": {"type": "BOOLEAN"},
            "options": _array(option),
        },
        ["id", "speaker", "state_context", "text", "is_end", "options"],
    )
    profile = _object(
        {
            "system_name": _string(),
            "display_name": _string(),
            "personality_tags": _array(_string()),
            "faction": names("factions"),
        },
        ["system_name", "display_name", "personality_tags", "faction"],
    )
    schema = _object(
        {"profile": profile, "root_node": _string(), "nodes": _array(node, min_items=1)},
        ["profile", "root_node", "nodes"],
    )
    return SchemaBuild(schema, demoted, {kind: vocabularies[kind] for kind in demoted})


def npc_response_schema(world_spec: WorldSpec, *, enum_baseline: int = DEFAULT_ENUM_BASELINE) -> dict:
    """Just the schema of build_npc_schema, for callers that do not need to know what was demoted."""
    return build_npc_schema(world_spec, enum_baseline=enum_baseline).schema


def object_depth(schema: dict) -> int:
    """How many objects are nested inside each other, the root included."""
    if schema.get("type") == "ARRAY":
        return object_depth(schema["items"])
    if schema.get("type") != "OBJECT":
        return 0
    return 1 + max((object_depth(child) for child in schema.get("properties", {}).values()), default=0)
