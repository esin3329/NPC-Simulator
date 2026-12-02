"""Validation report, field-compatible with the v1 QA report that the dashboard reads."""

from typing import Any

from pydantic import ValidationError

from npcdoc.losses import ImportLoss, unresolved_losses
from npcdoc.models import NpcDocument, WorldSpec
from validation.graph import Finding, check_graph
from validation.rules import (
    DEFAULT_MAX_LINE_LENGTH,
    check_endings,
    check_lint,
    check_openable,
    check_references,
)
from validation.simulate import MAX_CONFIGURATIONS, MAX_TRANSITIONS, simulate


# Raise this whenever a change can alter a report, so that cached reports are recomputed.
VALIDATOR_VERSION = 1
_SEVERITIES = ("critical", "major", "minor")
_SCORE_PENALTY = {"critical": 35, "major": 15, "minor": 5}
_MAX_SCHEMA_ERRORS = 100


def _text(finding: Finding) -> str:
    return f"{finding.location}: {finding.message}"


def _schema_findings(error: ValidationError, source: str) -> list[Finding]:
    return [
        Finding(
            "critical",
            "schema_error",
            ".".join([source, *(str(part) for part in item["loc"])]),
            item["msg"],
        )
        for item in error.errors()[:_MAX_SCHEMA_ERRORS]
    ]


def _parse(model, data: Any, source: str) -> tuple[Any, list[Finding]]:
    try:
        # Accept an instance too, but validate its current contents (it may have been edited).
        if isinstance(data, model):
            data = data.model_dump()
        return model.model_validate(data), []
    except ValidationError as exc:
        return None, _schema_findings(exc, source)


def _readiness_and_score(grouped: dict[str, list[str]]) -> tuple[str, int]:
    score = 100 - sum(_SCORE_PENALTY[severity] * len(grouped[severity]) for severity in _SEVERITIES)
    if grouped["critical"]:
        readiness = "FAILED"
    elif any(grouped.values()):
        readiness = "NEEDS_REVIEW"
    else:
        readiness = "READY"
    return readiness, max(0, score)


def add_findings(report: dict, findings: list[Finding]) -> dict:
    """A copy of `report` with issues that only show beside other NPCs, as the export finds
    when it puts them together. Grade, status and score follow the same rules."""
    if not findings:
        return report
    result = dict(report)
    result["issue_details"] = report["issue_details"] + [item._asdict() for item in findings]
    result["issues"] = report["issues"] + [_text(item) for item in findings]
    result["issue_count"] = len(result["issues"])
    result["issues_by_severity"] = {
        severity: report["issues_by_severity"][severity]
        + [_text(item) for item in findings if item.severity == severity]
        for severity in _SEVERITIES
    }
    result["status"] = "FAILED"
    result["production_readiness"], result["overall_score"] = _readiness_and_score(result["issues_by_severity"])
    return result


def apply_import_losses(report: dict, losses: list[ImportLoss], document: Any) -> dict:
    """Return a copy of `report` with the losses that still apply to `document` listed, and
    readiness capped at NEEDS_REVIEW while any remain. Cached reports are stored without
    them, so resolving a loss needs no new validation."""
    remaining = list(losses)
    if remaining and isinstance(document, NpcDocument):
        remaining = unresolved_losses(remaining, document)
    result = dict(report)
    if remaining and result["production_readiness"] == "READY":
        result["production_readiness"] = "NEEDS_REVIEW"
    result["warnings"] = list(result["warnings"]) + [
        f"{loss.location}: lost in import: {loss.condition} ({loss.reason})" for loss in remaining
    ]
    result["import_losses"] = [loss.model_dump(mode="json") for loss in remaining]
    return result


def validate_npc(
    document: Any,
    world_spec: Any,
    *,
    max_depth: int | None = None,
    max_line_length: int = DEFAULT_MAX_LINE_LENGTH,
    scenarios: list[dict] | None = None,
    notes: list[Finding] | None = None,
    attempt: int = 1,
    max_configurations: int = MAX_CONFIGURATIONS,
    max_transitions: int = MAX_TRANSITIONS,
    import_losses: list[ImportLoss] | None = None,
) -> dict:
    """Validate raw data (or models) and always return a report. `scenarios` are optional
    variable presets, {"name": str, "variables": {key: str}}, simulated after the defaults.

    `notes` are "info" findings such as auto_set_state from normalize_state_transitions.
    They are listed under "info" and never affect the status or score.

    `max_configurations` and `max_transitions` limit each simulation; lower them where the
    answer must be quick. Schema, reference, graph and rule checks are always complete.

    `import_losses` are the losses stored with the revision. Those that still apply are
    listed under "import_losses", and while any remain, readiness is at best NEEDS_REVIEW.

    Reference checks run apart from parsing, so one report lists reference and graph
    problems together."""
    spec, findings = _parse(WorldSpec, world_spec, "world_spec")
    parsed, document_findings = _parse(NpcDocument, document, "npc")
    findings = findings + document_findings
    schema_valid = not findings
    warnings: list[Finding] = []
    simulations: list[dict] = []
    tree_findings: list[Finding] = []

    if parsed is not None and spec is not None:
        reference_findings = check_references(parsed, spec)
        openable, warnings = check_openable(parsed, spec)
        tree_findings = check_graph(parsed, max_depth) + check_endings(parsed) + openable
        findings += reference_findings + tree_findings + check_lint(parsed, max_line_length)
        limits = {"max_configurations": max_configurations, "max_transitions": max_transitions}
        simulations.append(simulate(parsed, spec, **limits))
        for position, scenario in enumerate(scenarios or [], start=1):
            simulations.append(
                simulate(
                    parsed,
                    spec,
                    variables=scenario.get("variables"),
                    name=str(scenario.get("name") or f"scenario_{position}"),
                    **limits,
                )
            )

    grouped = {
        severity: [_text(item) for item in findings if item.severity == severity] for severity in _SEVERITIES
    }
    readiness, score = _readiness_and_score(grouped)

    report = {
        "agent": "validator",
        "attempt": attempt,
        "status": "PASSED" if not findings else "FAILED",
        "issue_count": len(findings),
        "issues": [_text(item) for item in findings],
        "issue_details": [item._asdict() for item in findings],
        "warnings": [_text(item) for item in warnings],
        "info": [_text(item) for item in notes or []],
        "info_details": [item._asdict() for item in notes or []],
        "overall_score": score,
        "schema_valid": schema_valid,
        "dialogue_tree_valid": parsed is not None and spec is not None and not tree_findings,
        "production_readiness": readiness,
        "issues_by_severity": grouped,
        "validation_level": "DETERMINISTIC_DATA",
        "simulation": simulations,
    }
    return apply_import_losses(report, import_losses or [], parsed)
