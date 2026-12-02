"""v2 documents: a project-wide WorldSpec and per-NPC NpcDocument (design-v2.md 1.3).

The models check shape, length limits and id uniqueness. References into the WorldSpec
(states, factions, variables, actions) are checked by find_reference_problems, which the
model runs when a WorldSpec is passed as validation context. Graph rules (links,
reachability, cycles, depth) belong to the validation package, because a document with a
broken link must stay representable while it is being edited.

Nothing here depends on Gemini. The response_schema generator lives separately so it can
change with the schema measurements (T0) without touching the stored document format.
"""

import math
import re
from typing import Any, Literal, NamedTuple

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    ValidationInfo,
    field_validator,
    model_validator,
)


SCHEMA_VERSION = "2.0"
# project_id and npc_id become folder and file names in a Unity project (design-v2.md 3.1);
# these keep export paths well within Windows limits. Other ids keep the 128 of ID_PATTERN.
PROJECT_ID_MAX = 48
NPC_ID_MAX = 64
MAX_EFFECTS = 20
MAX_NODES = 500
MAX_OPTIONS_PER_NODE = 100
# Line of the end nodes the v1 converter adds. Players would see it, so lint keeps reporting it.
END_NODE_TEXT = "(대화 종료)"

# Ids end up in loc keys, file names, C# constants and Yarn titles, so they stay ASCII and
# dot-free ("." separates the parts of a loc_key).
ID_PATTERN = r"^[A-Za-z0-9_]{1,128}$"
# Variable keys are namespaced with dots, e.g. "player.reputation".
VARIABLE_KEY_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$"
LOC_KEY_PATTERN = r"^[A-Za-z0-9_]+(\.[A-Za-z0-9_]+)*$"

# Always available. Other actions must be declared in WorldSpec.actions.
BUILTIN_ACTIONS = ("set_variable", "set_state")
# Effect fields each known action needs. Project-specific actions have no required fields.
REQUIRED_EFFECT_FIELDS: dict[str, tuple[str, ...]] = {
    "set_variable": ("key", "value"),
    "set_state": ("state",),
    "give_item": ("item_id",),
    "start_quest": ("key",),
}

ConditionOperator = Literal["==", "!=", ">", ">=", "<", "<="]
ORDERING_OPERATORS = (">", ">=", "<", "<=")
VariableType = Literal["int", "float", "bool", "string"]

# C# int range; the runtime stores int variables as System.Int32.
_INT_MIN, _INT_MAX = -(2**31), 2**31 - 1


class _Model(BaseModel):
    # extra="forbid" turns a misspelled field into an error instead of silently dropping it.
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")


def _require_unique(values: list[str], what: str) -> None:
    seen: set[str] = set()
    for value in values:
        if value in seen:
            raise ValueError(f"duplicate {what} '{value}'")
        seen.add(value)


def parse_value(raw: str, variable_type: str) -> bool | int | float | str:
    """Convert a condition or effect value (always a string) to the variable's type."""
    if variable_type == "string":
        return raw
    text = raw.strip()
    if variable_type == "bool":
        if text in ("true", "false"):
            return text == "true"
    elif variable_type == "int":
        if re.fullmatch(r"-?[0-9]{1,10}", text) and _INT_MIN <= int(text) <= _INT_MAX:
            return int(text)
    elif variable_type == "float":
        if re.fullmatch(r"-?[0-9]{1,18}(\.[0-9]{1,18})?", text):
            return float(text)
    raise ValueError(f"'{raw}' is not a valid {variable_type} value")


# --- WorldSpec -------------------------------------------------------------------------


class Variable(_Model):
    key: str = Field(max_length=128, pattern=VARIABLE_KEY_PATTERN)
    type: VariableType
    default: StrictBool | StrictInt | StrictFloat | StrictStr

    @model_validator(mode="after")
    def default_matches_type(self) -> "Variable":
        value = self.default
        is_bool = isinstance(value, bool)
        valid = {
            "bool": is_bool,
            "int": isinstance(value, int) and not is_bool and _INT_MIN <= value <= _INT_MAX,
            "float": isinstance(value, (int, float)) and not is_bool and math.isfinite(value),
            "string": isinstance(value, str) and len(value) <= 500,
        }[self.type]
        if not valid:
            raise ValueError(f"default of variable '{self.key}' does not match type '{self.type}'")
        return self


class WorldSpec(_Model):
    """Vocabulary shared by every NPC in a project."""

    schema_version: Literal["2.0"]
    project_id: str = Field(pattern=ID_PATTERN, max_length=PROJECT_ID_MAX)
    states: list[str] = Field(min_length=1, max_length=50)
    variables: list[Variable] = Field(default_factory=list, max_length=200)
    factions: list[str] = Field(default_factory=list, max_length=100)
    actions: list[str] = Field(default_factory=list, max_length=100)

    @field_validator("states", "actions")
    @classmethod
    def valid_names(cls, values: list[str]) -> list[str]:
        if any(not value or len(value) > 128 for value in values):
            raise ValueError("names must be 1 to 128 characters")
        _require_unique(values, "name")
        return values

    @field_validator("factions")
    @classmethod
    def valid_factions(cls, values: list[str]) -> list[str]:
        if any(not value or len(value) > 200 for value in values):
            raise ValueError("faction names must be 1 to 200 characters")
        _require_unique(values, "faction")
        return values

    @model_validator(mode="after")
    def unique_variables(self) -> "WorldSpec":
        _require_unique([variable.key for variable in self.variables], "variable key")
        return self

    def variable_index(self) -> dict[str, Variable]:
        """Build once per pass: looking variables up one by one was half of the validation
        time on large documents. Not cached, because the model can be edited."""
        return {variable.key: variable for variable in self.variables}

    def allows_action(self, action: str) -> bool:
        return action in BUILTIN_ACTIONS or action in self.actions


# --- NpcDocument -----------------------------------------------------------------------


class Condition(_Model):
    """One comparison. All conditions on an option are combined with AND."""

    var: str = Field(min_length=1, max_length=128)
    op: ConditionOperator
    value: str = Field(max_length=500)


class Effect(_Model):
    """One flat object for every action (no anyOf); each action uses a subset of the fields."""

    action: str = Field(min_length=1, max_length=128)
    key: str | None = Field(default=None, max_length=128)
    value: str | None = Field(default=None, max_length=500)
    state: str | None = Field(default=None, max_length=128)
    item_id: str | None = Field(default=None, max_length=128)

    @field_validator("key", "state", "item_id")
    @classmethod
    def blank_means_absent(cls, value: str | None) -> str | None:
        # `value` is excluded: "" is a legitimate value for a string variable.
        return value or None


class Option(_Model):
    id: str = Field(pattern=ID_PATTERN)
    text: str = Field(min_length=1, max_length=500)
    next_node_id: str = Field(min_length=1, max_length=128)
    conditions: list[Condition] = Field(default_factory=list, max_length=20)
    effects: list[Effect] = Field(default_factory=list, max_length=MAX_EFFECTS)
    loc_key: str | None = Field(default=None, max_length=400, pattern=LOC_KEY_PATTERN)


class Node(_Model):
    id: str = Field(pattern=ID_PATTERN)
    speaker: str = Field(min_length=1, max_length=100)
    # Entry requirement: the node opens only while the NPC is in this state.
    state_context: str = Field(min_length=1, max_length=128)
    text: str = Field(min_length=1, max_length=4000)
    is_end: bool = False
    options: list[Option] = Field(default_factory=list, max_length=MAX_OPTIONS_PER_NODE)
    loc_key: str | None = Field(default=None, max_length=400, pattern=LOC_KEY_PATTERN)

    @model_validator(mode="after")
    def unique_option_ids(self) -> "Node":
        _require_unique([option.id for option in self.options], f"option id in node '{self.id}':")
        return self


class NpcProfile(_Model):
    system_name: str = Field(min_length=1, max_length=128)
    display_name: str = Field(min_length=1, max_length=200)
    personality_tags: list[str] = Field(default_factory=list, max_length=50)
    faction: str = Field(min_length=1, max_length=200)
    # State the NPC starts in. When omitted, the root node's state_context is used.
    initial_state: str | None = Field(default=None, min_length=1, max_length=128)


class AmbientLine(_Model):
    id: str = Field(pattern=ID_PATTERN)
    text: str = Field(min_length=1, max_length=500)
    loc_key: str | None = Field(default=None, max_length=400, pattern=LOC_KEY_PATTERN)


class NpcDocument(_Model):
    schema_version: Literal["2.0"]
    npc_id: str = Field(pattern=ID_PATTERN, max_length=NPC_ID_MAX)
    profile: NpcProfile
    root_node: str = Field(min_length=1, max_length=128)
    # Arrays instead of v1's id-keyed object, so a response_schema can describe them.
    nodes: list[Node] = Field(min_length=1, max_length=MAX_NODES)
    ambient_lines: list[AmbientLine] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def unique_ids_and_references(self, info: ValidationInfo) -> "NpcDocument":
        _require_unique([node.id for node in self.nodes], "node id")
        _require_unique([line.id for line in self.ambient_lines], "ambient line id")
        world_spec = (info.context or {}).get("world_spec")
        if world_spec is not None:
            problems = find_reference_problems(self, world_spec)
            if problems:
                raise ValueError("; ".join(f"{problem.location}: {problem.message}" for problem in problems))
        return self

    def node_map(self) -> dict[str, Node]:
        return {node.id: node for node in self.nodes}

    def initial_state(self) -> str | None:
        if self.profile.initial_state:
            return self.profile.initial_state
        root = self.node_map().get(self.root_node)
        return root.state_context if root else None


# --- References into the WorldSpec -----------------------------------------------------


class ReferenceProblem(NamedTuple):
    code: str
    location: str
    message: str


def _condition_problems(condition: Condition, variables: dict[str, Variable], location: str):
    variable = variables.get(condition.var)
    if variable is None:
        yield ReferenceProblem("unknown_variable", location, f"undeclared variable '{condition.var}'")
        return
    if condition.op in ORDERING_OPERATORS and variable.type not in ("int", "float"):
        yield ReferenceProblem(
            "invalid_operator",
            location,
            f"operator '{condition.op}' needs a numeric variable, but '{variable.key}' is {variable.type}",
        )
    try:
        parse_value(condition.value, variable.type)
    except ValueError as exc:
        yield ReferenceProblem("invalid_value", location, f"{exc} for variable '{variable.key}'")


def _effect_problems(effect: Effect, world_spec: WorldSpec, variables: dict[str, Variable], location: str):
    if not world_spec.allows_action(effect.action):
        yield ReferenceProblem("unknown_action", location, f"undeclared action '{effect.action}'")
        return
    missing = [
        name for name in REQUIRED_EFFECT_FIELDS.get(effect.action, ()) if getattr(effect, name) is None
    ]
    if missing:
        yield ReferenceProblem(
            "missing_effect_field", location, f"action '{effect.action}' is missing {', '.join(missing)}"
        )
    if effect.action == "set_state" and effect.state and effect.state not in world_spec.states:
        yield ReferenceProblem("unknown_state", location, f"undeclared state '{effect.state}'")
    if effect.action == "set_variable" and effect.key:
        variable = variables.get(effect.key)
        if variable is None:
            yield ReferenceProblem("unknown_variable", location, f"undeclared variable '{effect.key}'")
        elif effect.value is not None:
            try:
                parse_value(effect.value, variable.type)
            except ValueError as exc:
                yield ReferenceProblem("invalid_value", location, f"{exc} for variable '{variable.key}'")


def find_reference_problems(document: NpcDocument, world_spec: WorldSpec) -> list[ReferenceProblem]:
    """Every use of a state, faction, variable or action that the WorldSpec does not allow."""
    problems: list[ReferenceProblem] = []
    variables = world_spec.variable_index()
    if world_spec.factions and document.profile.faction not in world_spec.factions:
        problems.append(
            ReferenceProblem("unknown_faction", "profile.faction", f"undeclared faction '{document.profile.faction}'")
        )
    initial = document.profile.initial_state
    if initial and initial not in world_spec.states:
        problems.append(ReferenceProblem("unknown_state", "profile.initial_state", f"undeclared state '{initial}'"))

    for node in document.nodes:
        if node.state_context not in world_spec.states:
            problems.append(
                ReferenceProblem(
                    "unknown_state", f"nodes.{node.id}.state_context", f"undeclared state '{node.state_context}'"
                )
            )
        for option in node.options:
            base = f"nodes.{node.id}.options.{option.id}"
            for index, condition in enumerate(option.conditions):
                problems.extend(_condition_problems(condition, variables, f"{base}.conditions.{index}"))
            for index, effect in enumerate(option.effects):
                problems.extend(_effect_problems(effect, world_spec, variables, f"{base}.effects.{index}"))
    return problems


def parse_npc_document(data: Any, world_spec: WorldSpec) -> NpcDocument:
    """Parse and check an NPC against its project. Raises pydantic.ValidationError."""
    return NpcDocument.model_validate(data, context={"world_spec": world_spec})
