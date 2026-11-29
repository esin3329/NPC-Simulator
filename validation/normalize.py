"""Deterministic repair of state transitions in generated or converted documents (design-v2.md 1.3.2).

For new model output (T2) and v1 conversion (T5) only. Do not apply it to documents a person
edited: their intent is unknown, so the validator reports state_mismatch instead.
"""

from typing import NamedTuple

from npcdoc.models import MAX_EFFECTS, Effect, NpcDocument
from validation.graph import Finding
from validation.rules import has_project_action, state_after


class Normalization(NamedTuple):
    document: NpcDocument
    # One "info" finding per added effect. Pass them to validate_npc(notes=...) to list them
    # in the report; len() is the count to record in metrics.
    notes: list[Finding]


def normalize_state_transitions(document: NpcDocument) -> Normalization:
    """Return a copy in which every option leads to a node that can open.

    When the state after an option differs from the target's state_context, set_state for the
    target is appended as the last effect. Left alone: options with project actions (game code
    may change the state), broken links, and options already holding the maximum number of
    effects, which the validator keeps reporting. Applying it twice changes nothing more."""
    result = document.model_copy(deep=True)
    nodes = result.node_map()
    notes = []
    for node in result.nodes:
        for option in node.options:
            target = nodes.get(option.next_node_id)
            if (
                target is None
                or state_after(node, option) == target.state_context
                or has_project_action(option)
                or len(option.effects) >= MAX_EFFECTS
            ):
                continue
            option.effects.append(Effect(action="set_state", state=target.state_context))
            notes.append(
                Finding(
                    "info",
                    "auto_set_state",
                    f"nodes.{node.id}.options.{option.id}.effects.{len(option.effects) - 1}",
                    f"added set_state '{target.state_context}' so that node '{target.id}' can open",
                )
            )
    return Normalization(result, notes)
