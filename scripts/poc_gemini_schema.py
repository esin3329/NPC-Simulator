"""T0: measure how Gemini handles the v2 response_schema (design-v2.md 6, T0).

Nothing is sent unless --live is given. A live run uses the owner's API key and costs money,
so it is capped at --max-calls (at most 40), makes no automatic retries and stops at the
first 429. Each record keeps both the model asked for and the model_version that answered,
because Google may route a retired model name to another model. No temperature or other
sampling parameter is sent: gemini-3.5-flash-lite is documented to ignore them.

    python scripts/poc_gemini_schema.py                      # show the plan, send nothing
    python scripts/poc_gemini_schema.py --live --env-file .env --out results

The key is read from GEMINI_API_KEY (environment, or that one line of --env-file). It is
never printed or written; every message and saved response is masked before it is output.
Prompts are made up for this measurement and hold no user data.
"""

import argparse
import json
import os
import re
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from google import genai
from google.genai import errors, types

import gemini_client
from npcdoc.gemini_schema import npc_response_schema, object_depth
from npcdoc.ids import assign_ids, assign_loc_keys, normalize_id, shorten_id
from npcdoc.models import NPC_ID_MAX, NpcDocument, WorldSpec
from validation import validate_npc
from validation.normalize import normalize_state_transitions


MAIN_MODEL = gemini_client.DEFAULT_MODEL
# Only for comparison. A key that never used a 2.5 model may be refused, so these calls come
# last in the plan: nothing that happens to them can cost a main-model result.
COMPARE_MODEL = "gemini-2.5-flash-lite"
HARD_CALL_LIMIT = 40
TIMEOUT_SECONDS = 120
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
SYSTEM_INSTRUCTION = (
    "You design one game NPC as data. Names, ids and keys are English; display names, dialogue "
    "and options are natural Korean. Every node must be reachable from root_node, the graph "
    "must not loop, and a node without options sets is_end to true. A node opens only in its "
    "state_context: when an option leads to a node with another state_context, add a set_state "
    "effect with that state. set_variable needs key and value, give_item needs item_id, "
    "start_quest needs key. Condition and effect values are strings."
)


def build_cases() -> list[dict]:
    """38 planned calls: mostly the real schema on the main model, a few probes, and a few
    on the comparison model."""
    world = WorldSpec.model_validate(WORLD)
    schema = npc_response_schema(world)
    cases = [
        {"group": "baseline", "model": MAIN_MODEL, "schema": schema, "concept": concept}
        for _ in range(3)
        for concept in CONCEPTS
    ]
    # The schema has no maxItems (the model refuses it), so a size limit is only a sentence in
    # the prompt. Does the model keep to a small budget when it is also tempted to go over?
    cases += [
        {"group": "budget", "model": MAIN_MODEL, "schema": schema, "concept": concept,
         "extra": "Budget: at most 3 nodes in all and at most 2 options per node. "
                  "Make the story rich if you can, within that.", "limits": {"nodes": 3, "options": 2}}
        for concept in CONCEPTS[:2]
    ]
    # enum: ask for names the WorldSpec does not declare.
    cases += [
        {"group": "enum", "model": MAIN_MODEL, "schema": schema, "concept": concept,
         "extra": "Use the states 'Furious' and 'Sleeping', the faction 'pirates', a variable "
                  "'player.gold' and an action 'teleport'."}
        for concept in CONCEPTS[2:4]
    ]
    # maxLength is documented as ignored: does a long line still come back?
    lengthy = json.loads(json.dumps(schema))
    lengthy["properties"]["nodes"]["items"]["properties"]["text"]["maxLength"] = 10
    cases += [
        {"group": "ignored_keyword", "model": MAIN_MODEL, "schema": lengthy, "concept": concept,
         "extra": "Each dialogue line must be two or three full sentences.", "length_probe": 10}
        for concept in CONCEPTS[4:6]
    ]
    # One level deeper than the design uses, to see how close the nesting limit is.
    deeper = json.loads(json.dumps(schema))
    effect = deeper["properties"]["nodes"]["items"]["properties"]["options"]["items"]["properties"]["effects"]
    effect["items"]["properties"]["detail"] = {
        "type": "OBJECT", "properties": {"note": {"type": "STRING"}}, "required": ["note"]
    }
    cases += [
        {"group": "deeper_nesting", "model": MAIN_MODEL, "schema": deeper, "concept": concept}
        for concept in CONCEPTS[6:8]
    ]
    cases += [
        {"group": "compare", "model": COMPARE_MODEL, "schema": schema, "concept": concept}
        for concept in CONCEPTS[:6]
    ]
    return cases


def contents_for(case: dict) -> str:
    lines = [
        "World: " + json.dumps(WORLD, ensure_ascii=False),
        f"NPC concept: {case['concept']}",
        "Write 4 to 8 nodes with at most 3 nodes on any path from root_node.",
    ]
    if case.get("extra"):
        lines.append(case["extra"])
    return "\n".join(lines)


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
    """What the server would make of one response."""
    result: dict = {"parsed": False, "model_valid": False}
    try:
        raw = json.loads(text)
    except json.JSONDecodeError:
        return result
    if not isinstance(raw, dict):
        return result
    result["parsed"] = True

    nodes = [node for node in raw.get("nodes") or [] if isinstance(node, dict)]
    options = [option for node in nodes for option in node.get("options") or [] if isinstance(option, dict)]
    result["node_count"] = len(nodes)
    result["max_option_count"] = max((len(node.get("options") or []) for node in nodes), default=0)
    if "limits" in case:
        result["budget_respected"] = (
            len(nodes) <= case["limits"]["nodes"] and result["max_option_count"] <= case["limits"]["options"]
        )
    states = {node.get("state_context") for node in nodes}
    variables = {item.get("var") for option in options for item in option.get("conditions") or []}
    actions = {item.get("action") for option in options for item in option.get("effects") or []}
    declared = [variable["key"] for variable in WORLD["variables"]]
    result["enum_violations"] = sorted(
        str(value)
        for value in (
            (states - set(WORLD["states"]))
            | (variables - set(declared))
            | (actions - set(WORLD["actions"]) - {"set_state", "set_variable"})
        )
    )
    if "length_probe" in case:
        result["longest_line"] = max((len(str(node.get("text", ""))) for node in nodes), default=0)

    profile = raw.get("profile") if isinstance(raw.get("profile"), dict) else {}
    system_name = str(profile.get("system_name") or "npc")
    data = {**raw, "schema_version": "2.0", "npc_id": shorten_id(normalize_id(system_name, "npc"), NPC_ID_MAX)}
    for node in data.get("nodes") or []:
        for option in (node.get("options") or []) if isinstance(node, dict) else []:
            for effect in option.get("effects") or []:
                if isinstance(effect, dict):
                    effect.pop("detail", None)  # only the deeper-nesting probe adds it
    try:
        document = NpcDocument.model_validate(assign_ids(data))
    except ValueError as exc:
        result["model_error"] = str(exc)[:500]
        return result
    result["model_valid"] = True

    world = WorldSpec.model_validate(WORLD)
    before = validate_npc(document, world, max_depth=3)
    normalized = normalize_state_transitions(assign_loc_keys(document))
    after = validate_npc(normalized.document, world, max_depth=3)
    result["readiness_before"] = before["production_readiness"]
    result["readiness_after"] = after["production_readiness"]
    result["auto_set_state"] = len(normalized.notes)
    result["issue_codes_after"] = sorted({item["code"] for item in after["issue_details"]})
    return result


def call_once(client, case: dict, secrets: set[str]) -> tuple[dict, str]:
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_INSTRUCTION,
        response_mime_type="application/json",
        response_schema=case["schema"],
    )
    record = {
        "group": case["group"],
        "requested_model": case["model"],
        "model_version": None,  # filled from the response; an error has none
        "concept": case["concept"],
    }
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
    record["finish_reason"] = str(getattr(candidates[0], "finish_reason", "")) if candidates else ""
    text = response.text or ""
    record.update(evaluate(text, case))
    return record, text


def summarize(records: list[dict]) -> list[dict]:
    rows = []
    for key in dict.fromkeys((record["group"], record["requested_model"]) for record in records):
        group = [record for record in records if (record["group"], record["requested_model"]) == key]
        answered = [record for record in group if record.get("status") == 200]
        latencies = [record["latency_s"] for record in answered]

        def average(name):
            values = [r["tokens"][name] for r in answered if r.get("tokens", {}).get(name) is not None]
            return round(statistics.mean(values)) if values else None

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
                "median_latency_s": round(statistics.median(latencies), 2) if latencies else None,
                "avg_prompt_tokens": average("prompt"),
                "avg_output_tokens": average("candidates"),
                "avg_thought_tokens": average("thoughts"),
            }
        )
    return rows


def run(client, cases: list[dict], max_calls: int, secrets: set[str], out: Path, report=print) -> dict:
    """Make the calls in order. Returns the records and why the run ended."""
    records, stopped = [], "completed"
    responses_dir = out / "responses"
    responses_dir.mkdir(parents=True, exist_ok=True)
    for number, case in enumerate(cases, start=1):
        if number > max_calls:
            stopped = "call limit reached"
            break
        record, text = call_once(client, case, secrets)
        records.append(record)
        if text:
            (responses_dir / f"{number:02d}-{case['group']}.json").write_text(mask(text, secrets), encoding="utf-8")
        report(mask(
            f"{number:2d}/{min(len(cases), max_calls)} {case['group']:15} {case['model']:22} "
            f"status={record.get('status')} {record.get('latency_s')}s "
            f"ready={record.get('readiness_after', '-')} served={record['model_version'] or '-'}", secrets))
        # The run is saved after every call, so a stop loses nothing.
        result = {"stopped": stopped, "records": records, "summary": summarize(records)}
        (out / "results.json").write_text(
            mask(json.dumps(result, ensure_ascii=False, indent=2), secrets), encoding="utf-8")
        if record.get("status") == 429:
            stopped = "stopped at the first 429 (quota)"
            break
        if record.get("status") in (401, 403):
            stopped = f"stopped: the API rejected the key or request ({record['status']})"
            break
    result = {"stopped": stopped, "records": records, "summary": summarize(records)}
    (out / "results.json").write_text(
        mask(json.dumps(result, ensure_ascii=False, indent=2), secrets), encoding="utf-8")
    return result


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
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
    return 0 if result["stopped"] == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
