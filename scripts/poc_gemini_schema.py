"""T0: measure how Gemini handles the v2 response_schema (design-v2.md 6, T0, revised 2026-12-03).

Nothing is sent unless --live is given. A live run uses the owner's API key and costs money,
so it is capped at --max-calls (at most 40), makes no automatic retries and stops at the
first 429. Every call goes to the app's default model; the comparison model is gone because
this key gets a 404 from it. Each record keeps both the model asked for and the model_version
that answered, because Google may route a retired model name to another model. No temperature
or other sampling parameter is sent: gemini-3.5-flash-lite is documented to ignore them.

The plan is 38 calls:

* baseline (24): the real schema (no maxItems) for the default World Spec, 8 concepts x 3.
* max_world_spec (6): a World Spec at every document limit (50 states, 200 variables, 100
  actions, 100 factions) with every name an enum (enum_baseline 10_000, so nothing is demoted).
  Does the model take a schema that big, or answer 400?
* adaptive (8): decided by the max_world_spec results.
  - Any HTTP 400 there: enum_demotion. Walk npcdoc.gemini_schema.DEMOTION_ORDER (variables, then
    factions, actions, states), one more vocabulary turned into plain strings per call, until a
    call passes. The rest of the calls repeat the last passing and the last failing level to see
    whether that boundary holds. The enum_count of the passing level is the baseline to set.
  - No 400: max_output_tokens. Four limits, from roomy to tight, twice each: does the model keep
    to the limit (thinking tokens count against it) and what is the finish_reason?

    python scripts/poc_gemini_schema.py                      # show the plan, send nothing
    python scripts/poc_gemini_schema.py --live --env-file .env --out results

The key is read from GEMINI_API_KEY (environment, or that one line of --env-file). It is
never printed or written; every message and saved response is masked before it is output.
Prompts are made up for this measurement and hold no user data.
"""

import argparse
import functools
import json
import os
import re
import statistics
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from google import genai
from google.genai import errors, types

import gemini_client
from agents.generate import DEFAULT_MAX_DIALOGUE_DEPTH, SYSTEM_INSTRUCTION, budget_overrun, build_prompt
from npcdoc.gemini_schema import DEFAULT_BUDGET, DEFAULT_ENUM_BASELINE, DEMOTION_ORDER, build_npc_schema, object_depth
from npcdoc.ids import assign_ids, assign_loc_keys, normalize_id, shorten_id
from npcdoc.models import BUILTIN_ACTIONS, NPC_ID_MAX, NpcDocument, WorldSpec
from validation import validate_npc
from validation.normalize import normalize_state_transitions


MAIN_MODEL = gemini_client.DEFAULT_MODEL
HARD_CALL_LIMIT = 40
BASELINE_CALLS = 24
MAX_WORLD_CALLS = 6
ADAPTIVE_CALLS = 8
TIMEOUT_SECONDS = 120
# Enough to keep every name of the largest World Spec as an enum: nothing is demoted.
NO_DEMOTION_BASELINE = 10_000
# From roomy to tight, twice each (two concepts). Thinking tokens count against the limit.
OUTPUT_TOKEN_LIMITS = (16384, 4096, 1536, 512)
# gemini-3.5-flash-lite prices (USD per 1M tokens); output includes thinking tokens.
INPUT_USD_PER_MILLION = 0.30
OUTPUT_USD_PER_MILLION = 2.50
GROUP_DEMOTION = "enum_demotion"
GROUP_OUTPUT = "max_output_tokens"
_KEY_PATTERN = re.compile(r"AIza[0-9A-Za-z_\-]{20,}")

WORLD = {
    "schema_version": "2.0",
    "project_id": "prj_t0",
    "states": ["Idle", "Guarded", "Trusting", "Hostile"],
    "variables": [
        {"key": "player.reputation", "type": "int", "default": 0},
        {"key": "quest.incinerator_key", "type": "bool", "default": False},
        {"key": "player.title", "type": "string", "default": ""},
    ],
    "factions": ["wardens", "scavengers"],
    "actions": ["give_item", "start_quest", "open_shop"],
}
CONCEPTS = [
    "폐쇄된 기록 보관소를 지키는 기억 수집가",
    "희귀 부품을 파는 의심 많은 떠돌이 상인",
    "마을의 실종 사건을 부탁하지만 단서를 숨기는 퀘스트 제공자",
    "침입자를 비웃지만 명예로운 결투에는 약한 유적 수문장",
    "농담으로 긴장을 풀지만 위험 앞에서는 냉정한 정찰병 동료",
    "열쇠를 가진 플레이어에게만 비밀을 말하는 소각로 관리인",
    "평판이 낮으면 말을 아끼는 도서관 사서",
    "빚을 갚으라고 재촉하다가 사정을 들으면 누그러지는 대부업자",
]


@functools.lru_cache(maxsize=1)
def default_world() -> WorldSpec:
    return WorldSpec.model_validate(WORLD)


@functools.lru_cache(maxsize=1)
def max_world_spec() -> WorldSpec:
    """A World Spec at every WorldSpec limit: 50 states, 200 variables, 100 actions and 100
    factions. The default WORLD's names come first so the concepts still make sense."""
    value_types = ("bool", "int", "float", "string")
    defaults = {"bool": False, "int": 0, "float": 0.5, "string": ""}
    variables = list(WORLD["variables"])
    for index in range(200 - len(variables)):
        kind = value_types[index % len(value_types)]
        variables.append({"key": f"world.var_{index:03d}", "type": kind, "default": defaults[kind]})
    return WorldSpec.model_validate(
        {
            "schema_version": "2.0",
            "project_id": "prj_t0_max",
            "states": WORLD["states"] + [f"State{index:02d}" for index in range(50 - len(WORLD["states"]))],
            "variables": variables,
            "factions": WORLD["factions"] + [f"faction_{index:03d}" for index in range(100 - len(WORLD["factions"]))],
            "actions": WORLD["actions"] + [f"action_{index:03d}" for index in range(100 - len(WORLD["actions"]))],
        }
    )


def count_enum_values(schema: dict) -> int:
    """How many World Spec names the schema holds as enums, each vocabulary once (the states
    appear in two places). The fixed operator enum is not counted: this is the number that
    npcdoc.gemini_schema's enum_baseline limits."""
    seen: set[tuple] = set()

    def walk(node, name=""):
        if not isinstance(node, dict):
            return
        if "enum" in node and name != "op":
            seen.add(tuple(node["enum"]))
        for key, child in node.get("properties", {}).items():
            walk(child, key)
        walk(node.get("items"), name)

    walk(schema)
    return sum(len(values) for values in seen)


def schema_case(group: str, world: WorldSpec, concept: str, *, enum_baseline: int | None = None, **extra) -> dict:
    """One planned call: `world`'s schema (enum_baseline None is the generator's default) and
    the prompt-side lists of whatever the schema demoted."""
    build = build_npc_schema(world) if enum_baseline is None else build_npc_schema(world, enum_baseline=enum_baseline)
    return {
        "group": group,
        "model": MAIN_MODEL,
        "world": world,
        "schema": build.schema,
        "allowed": build.allowed,
        "schema_demoted": list(build.demoted),
        "enum_count": count_enum_values(build.schema),
        "enum_baseline": DEFAULT_ENUM_BASELINE if enum_baseline is None else enum_baseline,
        "concept": concept,
        **extra,
    }


def build_cases() -> list[dict]:
    """38 planned calls, all on the main model. The last 8 are placeholders: what they ask
    depends on how the max_world_spec calls came out (see resolve_adaptive)."""
    world = default_world()
    baseline = schema_case("baseline", world, CONCEPTS[0])
    cases = [dict(baseline, concept=concept) for _ in range(3) for concept in CONCEPTS]
    big = schema_case("max_world_spec", max_world_spec(), CONCEPTS[0], enum_baseline=NO_DEMOTION_BASELINE)
    cases += [dict(big, concept=concept) for concept in CONCEPTS[:MAX_WORLD_CALLS]]
    cases += [{"group": "adaptive", "model": MAIN_MODEL, "pending": True} for _ in range(ADAPTIVE_CALLS)]
    return cases


@functools.lru_cache(maxsize=1)
def demotion_steps() -> tuple[int, ...]:
    """The enum_baseline that demotes one more vocabulary of the max World Spec per step, in
    DEMOTION_ORDER: the enum total left after each demotion (variables, factions, ...)."""
    sizes = {kind: len(values) for kind, values in build_npc_schema(max_world_spec(), enum_baseline=0).allowed.items()}
    remaining, steps = sum(sizes.values()), []
    for kind in DEMOTION_ORDER:
        if sizes.get(kind):
            remaining -= sizes[kind]
            steps.append(remaining)
    return tuple(steps)


def _demotion_case(records: list[dict]) -> dict | None:
    steps = demotion_steps()
    done = [record for record in records if record["group"] == GROUP_DEMOTION]
    if len(done) >= ADAPTIVE_CALLS:
        return None
    stepped = [record for record in done if record.get("role") == "step"]
    passed = next((index for index, record in enumerate(stepped) if record.get("status") == 200), None)
    if passed is None:
        if len(stepped) >= len(steps):
            return None  # not even a schema without enums passes: the 400 is not about enums
        return schema_case(GROUP_DEMOTION, max_world_spec(), CONCEPTS[0], enum_baseline=steps[len(stepped)], role="step")
    # The boundary is between the passing level and the one before it: repeat both, alternately.
    if (len(done) - len(stepped)) % 2 == 0:
        return schema_case(
            GROUP_DEMOTION, max_world_spec(), CONCEPTS[0], enum_baseline=steps[passed], role="boundary_pass")
    failing = steps[passed - 1] if passed else NO_DEMOTION_BASELINE
    return schema_case(GROUP_DEMOTION, max_world_spec(), CONCEPTS[0], enum_baseline=failing, role="boundary_fail")


def _output_case(records: list[dict]) -> dict | None:
    slot = sum(record["group"] == GROUP_OUTPUT for record in records)
    plan = [(limit, concept) for limit in OUTPUT_TOKEN_LIMITS for concept in CONCEPTS[:2]]
    if slot >= len(plan):
        return None
    limit, concept = plan[slot]
    return schema_case(GROUP_OUTPUT, default_world(), concept, max_output_tokens=limit)


def resolve_adaptive(records: list[dict]) -> dict | None:
    """The next call of the adaptive stage, or None when there is nothing more to learn.
    Any HTTP 400 on the max World Spec means its enums may be too many: look for the level
    that passes. Without one, the schema is fine: check that max_output_tokens is respected."""
    if any(record["group"] == "max_world_spec" and record.get("status") == 400 for record in records):
        return _demotion_case(records)
    return _output_case(records)


def contents_for(case: dict) -> str:
    """The production prompt (agents.generate.build_prompt): the case's World Spec, the
    generation budget text, and the allowed names of whatever the schema demoted."""
    return build_prompt(
        world_of(case),
        case["concept"],
        budget=DEFAULT_BUDGET,
        allowed=case.get("allowed") or {},
        max_dialogue_depth=DEFAULT_MAX_DIALOGUE_DEPTH,
    )


def world_of(case: dict) -> WorldSpec:
    world = case.get("world")
    if world is None:
        return default_world()
    return world if isinstance(world, WorldSpec) else WorldSpec.model_validate(world)


def mask(text: str, secrets: set[str]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return _KEY_PATTERN.sub("[REDACTED]", text)


def read_key(env_file: Path | None) -> str:
    """GEMINI_API_KEY from the environment, else from that line of the env file."""
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if not key and env_file and env_file.is_file():
        for line in env_file.read_text(encoding="utf-8-sig").splitlines():
            name, separator, value = line.strip().partition("=")
            if separator and name.strip() == "GEMINI_API_KEY":
                key = value.strip().strip('"').strip("'")
    return "" if key == "YOUR_GEMINI_API_KEY" else key


def evaluate(text: str, case: dict) -> dict:
    """What the server would make of one response, against the case's own World Spec."""
    result: dict = {"parsed": False, "model_valid": False}
    try:
        raw = json.loads(text)
    except json.JSONDecodeError:
        return result
    if not isinstance(raw, dict):
        return result
    result["parsed"] = True
    world = world_of(case)

    nodes = [node for node in raw.get("nodes") or [] if isinstance(node, dict)]
    options = [option for node in nodes for option in node.get("options") or [] if isinstance(option, dict)]
    result["node_count"] = len(nodes)
    result["max_option_count"] = max((len(node.get("options") or []) for node in nodes), default=0)
    states = {node.get("state_context") for node in nodes}
    variables = {item.get("var") for option in options for item in option.get("conditions") or []}
    actions = {item.get("action") for option in options for item in option.get("effects") or []}
    profile = raw.get("profile") if isinstance(raw.get("profile"), dict) else {}
    factions = {profile.get("faction")} if world.factions else set()
    result["enum_violations"] = sorted(
        str(value)
        for value in (
            (states - set(world.states))
            | (variables - {variable.key for variable in world.variables})
            | (actions - set(world.actions) - set(BUILTIN_ACTIONS))
            | (factions - set(world.factions))
        )
    )

    system_name = str(profile.get("system_name") or "npc")
    data = {**raw, "schema_version": "2.0", "npc_id": shorten_id(normalize_id(system_name, "npc"), NPC_ID_MAX)}
    try:
        document = NpcDocument.model_validate(assign_ids(data))
    except ValueError as exc:
        result["model_error"] = str(exc)[:500]
        return result
    result["model_valid"] = True
    result["budget_overrun"] = budget_overrun(document, DEFAULT_BUDGET)
    result["over_budget"] = bool(result["budget_overrun"])

    before = validate_npc(document, world, max_depth=DEFAULT_MAX_DIALOGUE_DEPTH)
    normalized = normalize_state_transitions(assign_loc_keys(document))
    after = validate_npc(normalized.document, world, max_depth=DEFAULT_MAX_DIALOGUE_DEPTH)
    result["readiness_before"] = before["production_readiness"]
    result["readiness_after"] = after["production_readiness"]
    result["auto_set_state"] = len(normalized.notes)
    result["issue_codes_after"] = sorted({item["code"] for item in after["issue_details"]})
    return result


def call_once(client, case: dict, secrets: set[str]) -> tuple[dict, str]:
    # Only these options: no temperature, top_p or top_k (the model ignores them).
    options = {
        "system_instruction": SYSTEM_INSTRUCTION,
        "response_mime_type": "application/json",
        "response_schema": case["schema"],
    }
    if case.get("max_output_tokens"):
        options["max_output_tokens"] = case["max_output_tokens"]
    config = types.GenerateContentConfig(**options)
    record = {
        "group": case["group"],
        "requested_model": case["model"],
        "model_version": None,  # filled from the response; an error has none
        "concept": case["concept"],
        "max_output_tokens": case.get("max_output_tokens"),
        "enum_count": case.get("enum_count") if case.get("enum_count") is not None else count_enum_values(case["schema"]),
        "schema_demoted": list(case.get("schema_demoted") or []),
    }
    for name in ("role", "enum_baseline"):
        if name in case:
            record[name] = case[name]
    started = time.perf_counter()
    try:
        response = client.models.generate_content(model=case["model"], contents=contents_for(case), config=config)
    except errors.APIError as exc:
        record.update(status=exc.code, error=mask(str(exc.message or exc.status or ""), secrets)[:500])
        record["latency_s"] = round(time.perf_counter() - started, 2)
        return record, ""
    except Exception as exc:  # a transport failure: record the type only
        record.update(status=None, error=type(exc).__name__, latency_s=round(time.perf_counter() - started, 2))
        return record, ""
    record.update(status=200, latency_s=round(time.perf_counter() - started, 2))
    record["model_version"] = getattr(response, "model_version", None)
    usage = getattr(response, "usage_metadata", None)
    record["tokens"] = {
        name: getattr(usage, f"{name}_token_count", None) for name in ("prompt", "candidates", "thoughts", "total")
    }
    candidates = getattr(response, "candidates", None) or []
    reason = getattr(candidates[0], "finish_reason", None) if candidates else None
    record["finish_reason"] = (getattr(reason, "name", None) or str(reason or "")) if candidates else ""
    if case.get("max_output_tokens"):
        written = (record["tokens"]["candidates"] or 0) + (record["tokens"]["thoughts"] or 0)
        record["within_max_output_tokens"] = written <= case["max_output_tokens"]
    text = response.text or ""
    record.update(evaluate(text, case))
    return record, text


def estimated_cost_usd(tokens: dict) -> float:
    """Dollars for one call; a missing count is zero. Output includes thinking tokens."""
    return (
        (tokens.get("prompt") or 0) * INPUT_USD_PER_MILLION / 1_000_000
        + ((tokens.get("candidates") or 0) + (tokens.get("thoughts") or 0)) * OUTPUT_USD_PER_MILLION / 1_000_000
    )


def summarize(records: list[dict]) -> list[dict]:
    """One row per (group, requested model). estimated_cost_usd is the average cost of one
    answered call (None when no answer reported usage)."""
    rows = []
    for key in dict.fromkeys((record["group"], record["requested_model"]) for record in records):
        group = [record for record in records if (record["group"], record["requested_model"]) == key]
        answered = [record for record in group if record.get("status") == 200]
        latencies = [record["latency_s"] for record in answered]
        metered = [record["tokens"] for record in answered if record.get("tokens")]
        accepted = [record["enum_count"] for record in answered if record.get("enum_count") is not None]
        rejected = [
            record["enum_count"] for record in group if record.get("status") == 400 and record.get("enum_count") is not None
        ]

        def average(name):
            values = [tokens[name] for tokens in metered if tokens.get(name) is not None]
            return round(statistics.mean(values)) if values else None

        overrun_items = Counter(item for record in answered for item in record.get("budget_overrun") or {})
        rows.append(
            {
                "group": key[0],
                "requested_model": key[1],
                "model_versions": sorted({record["model_version"] for record in answered if record["model_version"]}),
                "calls": len(group),
                "http_400": sum(record.get("status") == 400 for record in group),
                "other_errors": sum(record.get("status") not in (200, 400) for record in group),
                "parsed": sum(bool(record.get("parsed")) for record in answered),
                "model_valid": sum(bool(record.get("model_valid")) for record in answered),
                "ready_before": sum(record.get("readiness_before") == "READY" for record in answered),
                "ready_after": sum(record.get("readiness_after") == "READY" for record in answered),
                "enum_violations": sum(bool(record.get("enum_violations")) for record in answered),
                "budget_overrun_calls": sum(bool(record.get("over_budget")) for record in answered),
                "budget_overrun_by_item": {
                    item: overrun_items[item] for item in ("nodes", "options", "conditions", "effects", "tags")
                },
                "max_enum_count_accepted": max(accepted, default=None),
                "min_enum_count_rejected": min(rejected, default=None),
                "over_max_output_tokens": sum(record.get("within_max_output_tokens") is False for record in answered),
                "finish_reasons": dict(Counter(record.get("finish_reason") or "UNKNOWN" for record in answered)),
                "median_latency_s": round(statistics.median(latencies), 2) if latencies else None,
                "avg_prompt_tokens": average("prompt"),
                "avg_output_tokens": average("candidates"),
                "avg_thought_tokens": average("thoughts"),
                "estimated_cost_usd": (
                    round(statistics.mean(estimated_cost_usd(tokens) for tokens in metered), 8) if metered else None
                ),
            }
        )
    return rows


def _save(out: Path, stopped: str, records: list[dict], secrets: set[str]) -> None:
    result = {"stopped": stopped, "records": records, "summary": summarize(records)}
    (out / "results.json").write_text(mask(json.dumps(result, ensure_ascii=False, indent=2), secrets), encoding="utf-8")


def run(client, cases: list[dict], max_calls: int, secrets: set[str], out: Path, report=print) -> dict:
    """Make the calls in order. Returns the records and why the run ended. Placeholder cases
    ("pending") are filled in from the records so far; None means nothing is left to ask."""
    records, stopped = [], "completed"
    limit = min(max_calls, HARD_CALL_LIMIT)
    planned = min(len(cases), limit)
    responses_dir = out / "responses"
    responses_dir.mkdir(parents=True, exist_ok=True)
    for planned_case in cases:
        case = resolve_adaptive(records) if planned_case.get("pending") else planned_case
        if case is None:
            continue
        number = len(records) + 1
        if number > limit:
            stopped = "call limit reached"
            break
        record, text = call_once(client, case, secrets)
        records.append(record)
        if text:
            (responses_dir / f"{number:02d}-{case['group']}.json").write_text(mask(text, secrets), encoding="utf-8")
        report(mask(
            f"{number:2d}/{planned} {case['group']:15} {case['model']:22} "
            f"status={record.get('status')} {record.get('latency_s')}s "
            f"ready={record.get('readiness_after', '-')} served={record['model_version'] or '-'}", secrets))
        # The run is saved after every call, so a stop loses nothing.
        _save(out, stopped, records, secrets)
        if record.get("status") == 429:
            stopped = "stopped at the first 429 (quota)"
            break
        if record.get("status") in (401, 403):
            stopped = f"stopped: the API rejected the key or request ({record['status']})"
            break
    _save(out, stopped, records, secrets)
    return {"stopped": stopped, "records": records, "summary": summarize(records)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--live", action="store_true", help="really call the API (costs money)")
    parser.add_argument("--env-file", type=Path, help="file to read GEMINI_API_KEY from")
    parser.add_argument("--out", type=Path, default=Path("outputs/t0"), help="directory for results")
    parser.add_argument("--max-calls", type=int, default=HARD_CALL_LIMIT)
    arguments = parser.parse_args(argv)
    cases = build_cases()
    max_calls = max(0, min(arguments.max_calls, HARD_CALL_LIMIT))

    if not arguments.live:
        groups: dict[tuple, int] = {}
        for case in cases[:max_calls]:
            groups[(case["group"], case["model"])] = groups.get((case["group"], case["model"]), 0) + 1
        print(f"Dry run: nothing is sent. --live would make {sum(groups.values())} calls (limit {max_calls}):")
        for (group, model), count in groups.items():
            print(f"  {count:2d}  {group:15} {model}")
        if any(case.get("pending") for case in cases[:max_calls]):
            print(f"      adaptive: {GROUP_DEMOTION} if any max_world_spec call gets HTTP 400, else {GROUP_OUTPUT}")
        print(f"Schema object depth: {object_depth(cases[0]['schema'])}")
        return 0

    key = read_key(arguments.env_file)
    if not key:
        print("No GEMINI_API_KEY found in the environment or --env-file. Nothing was sent.")
        return 2
    # One attempt per call: automatic retries would exceed the call budget.
    client = genai.Client(api_key=key, http_options=gemini_client._http_options(TIMEOUT_SECONDS))
    result = run(client, cases, max_calls, {key}, arguments.out)
    print(f"\n{result['stopped']}; {len(result['records'])} calls. Results: {arguments.out / 'results.json'}")
    print(mask(json.dumps(result["summary"], ensure_ascii=False, indent=2), {key}))
    return 0 if result["stopped"] == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
