"""Game logic that an import could not carry over (design-v2.md 1.3.3).

A document that lost a condition is valid on its own, so validating it again would call it
READY although a once-locked option is now open. The losses are therefore stored with the
revision, carried to later ones, and cap readiness at NEEDS_REVIEW until they are resolved.
"""

from pydantic import BaseModel, ConfigDict, Field

from npcdoc.models import ID_PATTERN, Condition, NpcDocument


class ImportLoss(BaseModel):
    model_config = ConfigDict(extra="forbid")

    location: str = Field(max_length=300)
    node_id: str = Field(pattern=ID_PATTERN)
    option_id: str = Field(pattern=ID_PATTERN)
    # The original v1 condition, as JSON text.
    condition: str = Field(max_length=500)
    reason: str = Field(max_length=500)
    # The conditions the option had right after the import. A different one means that
    # someone has since put a condition on it.
    kept_conditions: list[Condition] = Field(default_factory=list, max_length=20)


def unresolved_losses(losses: list[ImportLoss], document: NpcDocument) -> list[ImportLoss]:
    """The losses that still apply to `document`. A loss is resolved when its option was
    removed or has gained a condition. (Acknowledging a loss is a phase 2 edit operation.)"""
    nodes = document.node_map()
    remaining = []
    for loss in losses:
        node = nodes.get(loss.node_id)
        option = next((item for item in node.options if item.id == loss.option_id), None) if node else None
        if option is None or any(condition not in loss.kept_conditions for condition in option.conditions):
            continue
        remaining.append(loss)
    return remaining
