"""Generation agent v2 (design-v2.md T2): one new NPC document from a concept.

The model writes the part of the document that npcdoc.gemini_schema describes. The server then
adds what it owns (schema_version, npc_id, ids, loc keys) and repairs state transitions.

Three kinds of limit meet here, from soft to hard:

* The generation budget (nodes, options, ...) is stated in the prompt and checked after the
  fact. A document over budget but inside the document limits is kept: the cost is only size,
  and a retry would raise the number of model calls. It is reported as the info finding
  generation_budget_exceeded and in metrics["budget_overrun"].
* The document limits and shape (npcdoc.models), the names the WorldSpec declares, and the
  critical findings of validation.validate_npc (missing root, broken link, unreachable node,
  cycle, depth over max_dialogue_depth) are hard. A document that breaks them is sent back
  to the model with the error (previous_error), at most MAX_RETRIES times. READY and
  NEEDS_REVIEW documents are accepted as they are.
* max_output_tokens caps what one call can cost, thinking tokens included. It defaults to
  DEFAULT_MAX_OUTPUT_TOKENS (T0: 30 uncapped calls peaked at 1,333 tokens; 4096 finished
  STOP+READY; 512 truncated once).

Gemini errors (429, 403, a deadline) are not retried here. gemini_client.generate_text has
already retried the transient ones, and orchestrator.public_error_message maps what is left.
"""

import json
import logging
import os
import time
from dataclasses import dataclass, field

from google.genai import types
from pydantic import ValidationError

from gemini_client import collect_usage, generate_text
from npcdoc.gemini_schema import (
    DEFAULT_BUDGET,
    DEFAULT_ENUM_BASELINE,
    GenerationBudget,
    build_npc_schema,
)
from npcdoc.ids import assign_ids, assign_loc_keys, is_windows_reserved, normalize_id, shorten_id
from npcdoc.models import NPC_ID_MAX, NpcDocument, WorldSpec
from validation import validate_npc
from validation.graph import Finding
from validation.normalize import normalize_state_transitions


logger = logging.getLogger("npc_simulator")

# Extra attempts after the first one, each with the previous error in the prompt.
MAX_RETRIES = 2
DEFAULT_MAX_DIALOGUE_DEPTH = 3
# Smallest max_output_tokens the setting accepts: below this almost nothing could be written.
MIN_OUTPUT_TOKENS = 256
# Default cap per call, thinking included: about three times the largest unbounded output seen
# in T0 (1,333 tokens), so a normal document is never cut short.
DEFAULT_MAX_OUTPUT_TOKENS = 4096
_MAX_ERROR_CHARS = 1000

SYSTEM_INSTRUCTION = (
    "You design one game NPC as data. Names, ids and keys are English; display names, dialogue "
    "and options are natural Korean. Every node must be reachable from root_node, the graph "
    "must not loop, and a node without options sets is_end to true. A node opens only in its "
    "state_context: when an option leads to a node with another state_context, add a set_state "
    "effect with that state. set_variable needs key and value, give_item needs item_id, "
    "start_quest needs key. Condition and effect values are strings."
)

# What the prompt calls the vocabularies that lost their enum (npcdoc.gemini_schema.DEMOTION_ORDER).
_ALLOWED_LABELS = {
    "variables": "variable keys (conditions and set_variable)",
    "factions": "factions (profile.faction)",
    "actions": "actions (effects)",
    "states": "states (state_context and set_state)",
}


class GenerationFailed(Exception):
    """The model never produced a valid document. `last_error` is what was wrong with the last
    try. It can quote the model's output, so it belongs in logs, not in a response."""

    def __init__(self, last_error: str, model_calls: int) -> None:
        super().__init__(f"No valid NPC document after {model_calls} model calls.")
        self.last_error = last_error
        self.model_calls = model_calls


@dataclass
class Generation:
    document: NpcDocument
    # Info findings (auto_set_state, generation_budget_exceeded). Pass them to
    # validation.validate_npc(notes=...) so that the report lists them.
    notes: list[Finding] = field(default_factory=list)
    metrics: dict = field(default_factory=dict)
    # The report of the accepted document (never FAILED), computed with `notes`.
    validation: dict | None = None


def _env_int(name: str, minimum: int) -> int | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        return max(minimum, int(raw))
    except ValueError:
        logger.warning("Ignoring invalid %s; the default applies.", name)
        return None


def get_max_output_tokens() -> int:
    """V2_GENERATE_MAX_OUTPUT_TOKENS (at least MIN_OUTPUT_TOKENS), or DEFAULT_MAX_OUTPUT_TOKENS
    while it is unset or invalid. The default comes from the 2026-12-03 T0 live measurement:
    unbounded output peaked at 1,333 tokens over 30 calls, 4096 finished STOP+READY 2/2, and
    512 truncated once (MAX_TOKENS)."""
    value = _env_int("V2_GENERATE_MAX_OUTPUT_TOKENS", MIN_OUTPUT_TOKENS)
    return DEFAULT_MAX_OUTPUT_TOKENS if value is None else value


def get_enum_baseline() -> int:
    """V2_SCHEMA_ENUM_BASELINE: how many World Spec names the schema may hold as enums."""
    value = _env_int("V2_SCHEMA_ENUM_BASELINE", 0)
    return DEFAULT_ENUM_BASELINE if value is None else value


def budget_text(budget: GenerationBudget) -> str:
    return (
        f"Budget: at most {budget.nodes} nodes in all, at most {budget.options} options per node, "
        f"at most {budget.conditions} conditions and at most {budget.effects} effects per option, "
        f"at most {budget.tags} personality tags. Stay within it."
    )


def build_prompt(
    world_spec: WorldSpec,
    concept: str,
    *,
    budget: GenerationBudget,
    allowed: dict[str, list[str]],
    max_dialogue_depth: int,
    previous_error: str | None = None,
) -> str:
    low = min(4, budget.nodes)
    lines = [
        "World: " + json.dumps(world_spec.model_dump(mode="json"), ensure_ascii=False),
        f"NPC concept: {concept}",
        f"Write {low} to {budget.nodes} nodes with at most {max_dialogue_depth} nodes on any path from root_node.",
        budget_text(budget),
    ]
    for kind, values in allowed.items():
        lines.append(f"Use only these {_ALLOWED_LABELS[kind]}: {json.dumps(values, ensure_ascii=False)}")
    if previous_error:
        lines.append(
            "Your previous answer was rejected for this reason; fix it and answer again:\n"
            + previous_error[:_MAX_ERROR_CHARS]
        )
    return "\n".join(lines)


def _error_text(error: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(part) for part in item['loc']) or 'document'}: {item['msg']}" for item in error.errors()[:10]
    )


def parse_document(text: str, npc_id: str | None = None, world_spec: WorldSpec | None = None) -> NpcDocument:
    """The model's JSON as a document, with the server-owned fields added. With `world_spec`,
    names it does not declare are refused too. Raises ValueError with a message that is fit
    to send back to the model."""
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"The answer is not valid JSON: {exc.msg} at line {exc.lineno}, column {exc.colno}.") from exc
    if not isinstance(raw, dict):
        raise ValueError("The answer must be one JSON object.")
    if npc_id is None:
        profile = raw.get("profile") if isinstance(raw.get("profile"), dict) else {}
        npc_id = shorten_id(normalize_id(str(profile.get("system_name") or "npc"), "npc"), NPC_ID_MAX)
        if is_windows_reserved(npc_id):
            # "con" is a valid id but cannot be a folder name in a Unity project on Windows.
            npc_id = shorten_id(f"{npc_id}_npc", NPC_ID_MAX)
    try:
        return NpcDocument.model_validate(
            assign_ids({**raw, "schema_version": "2.0", "npc_id": npc_id}),
            context={"world_spec": world_spec} if world_spec is not None else None,
        )
    except ValidationError as exc:
        raise ValueError(_error_text(exc)) from exc


def budget_overrun(document: NpcDocument, budget: GenerationBudget) -> dict[str, dict[str, int]]:
    """The budget items the document is over, each with the budget and what was found. Options,
    conditions and effects are the largest count on any one node or option."""
    found = {
        "nodes": len(document.nodes),
        "options": max((len(node.options) for node in document.nodes), default=0),
        "conditions": max((len(option.conditions) for node in document.nodes for option in node.options), default=0),
        "effects": max((len(option.effects) for node in document.nodes for option in node.options), default=0),
        "tags": len(document.profile.personality_tags),
    }
    return {
        name: {"budget": getattr(budget, name), "found": count}
        for name, count in found.items()
        if count > getattr(budget, name)
    }


def _overrun_finding(overrun: dict[str, dict[str, int]]) -> Finding:
    parts = ", ".join(f"{name} {item['found']} (budget {item['budget']})" for name, item in overrun.items())
    return Finding("info", "generation_budget_exceeded", "document", f"over the generation budget: {parts}")


def _critical_text(report: dict) -> str:
    """The critical findings of a report, as the reason to send back to the model."""
    items = [
        f"{item['location']}: {item['message']} ({item['code']})"
        for item in report["issue_details"]
        if item["severity"] == "critical"
    ]
    return "The document has critical problems: " + "; ".join(items[:10])


def _usage_totals(records: list[dict]) -> dict[str, int]:
    return {
        "input_tokens": sum(record.get("prompt_token_count") or 0 for record in records),
        "output_tokens": sum(record.get("candidates_token_count") or 0 for record in records),
        "thought_tokens": sum(record.get("thoughts_token_count") or 0 for record in records),
    }


def generate_npc(
    world_spec: WorldSpec,
    concept: str,
    *,
    max_dialogue_depth: int = DEFAULT_MAX_DIALOGUE_DEPTH,
    npc_id: str | None = None,
    api_key: str | None = None,
    budget: GenerationBudget = DEFAULT_BUDGET,
    max_output_tokens: int | None = None,
    enum_baseline: int | None = None,
    max_retries: int = MAX_RETRIES,
) -> Generation:
    """Generate one NPC for `world_spec`. `max_output_tokens` and `enum_baseline` default to
    their settings. Raises GenerationFailed when no acceptable document came back (the last
    attempt was unparsable, or its report was FAILED), and lets Gemini errors through unchanged."""
    if max_output_tokens is None:
        max_output_tokens = get_max_output_tokens()
    build = build_npc_schema(world_spec, enum_baseline=get_enum_baseline() if enum_baseline is None else enum_baseline)
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_INSTRUCTION,
        response_mime_type="application/json",
        response_schema=build.schema,
        max_output_tokens=max_output_tokens,
    )

    previous_error = None
    model_calls = 0
    latency = 0.0
    with collect_usage() as usage:
        for _ in range(max_retries + 1):
            prompt = build_prompt(
                world_spec,
                concept,
                budget=budget,
                allowed=build.allowed,
                max_dialogue_depth=max_dialogue_depth,
                previous_error=previous_error,
            )
            started = time.monotonic()
            try:
                text = generate_text(prompt, config, api_key=api_key)
            finally:
                latency += time.monotonic() - started
            model_calls += 1
            try:
                document = parse_document(text, npc_id, world_spec=world_spec)
            except ValueError as exc:
                previous_error = str(exc)
                continue

            overrun = budget_overrun(document, budget)
            normalized = normalize_state_transitions(assign_loc_keys(document))
            notes = list(normalized.notes)
            if overrun:
                notes.append(_overrun_finding(overrun))
            report = validate_npc(normalized.document, world_spec, max_depth=max_dialogue_depth, notes=notes)
            if report["production_readiness"] == "FAILED":
                # Links, reachability, cycles, depth and references the model can fix.
                previous_error = _critical_text(report)
                continue
            metrics = {
                "model_calls": model_calls,
                "retries": model_calls - 1,
                "auto_set_state": len(normalized.notes),
                "budget_overrun": overrun,
                "schema_demoted": list(build.demoted),
                "max_output_tokens": max_output_tokens,
                **_usage_totals(usage),
                "latency_ms": round(latency * 1000),
            }
            return Generation(normalized.document, notes, metrics, report)
    raise GenerationFailed(previous_error or "", model_calls)
