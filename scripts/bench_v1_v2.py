"""T13: measure v1 (LLM-written C#) against v2 (NPC document) on the same concepts (design-v2.md 6, T13).

For each of up to 20 Korean NPC concepts, in the mode(s) asked for:
  v1  Orchestrator.execute_pipeline: design, C# developer, static QA and self-healing. The C#
      is saved to <out>/v1_cs/<slug>.cs, ready for the Unity batch compile (T11).
  v2  pipeline_v2.run_generate_npc_pipeline, then the Unity export zip, saved to
      <out>/v2_exports/<slug>.zip.
Both record success, readiness, LLM calls, tokens (input, output and thinking apart), latency
and an estimated cost. results.json is rewritten after every run, and --write-report renders
it as Markdown. What this script cannot measure (the Unity compile of v1's C#, the Unity
import of v2's zip) is reported as not measured, never estimated.

Nothing is sent unless --live is given; without it the plan is printed and the key file is
not read. The key comes from GEMINI_API_KEY or the line of --env-file. A 429 or a 401/403
stops the whole run at once and keeps what was measured. The key never reaches any output.

Both modes run in temporary directories, so outputs/generations and the document store of
the repository are untouched. Prompts are made up for this measurement and hold no user data.
"""

import argparse
import json
import statistics
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from google.genai import errors

import gemini_client
from agents.generate import GenerationFailed
from export.unity_zip import UnityExport, build_unity_export
from orchestrator import Orchestrator
from pipeline_v2 import failure_of, run_generate_npc_pipeline
from schemas import GenerateNpcRequest
from scripts import poc_gemini_schema as poc
from storage.documents import DocumentStore


HARD_CONCEPT_LIMIT = 20
MODES = ("both", "v1", "v2")
OWNER_ID = "bench-owner"
PROJECT_ID = "prj_bench"
# The v1 QA's best answer: it checks the C# text only and never reports READY.
V1_READY_VALUE = "NEEDS_UNITY_COMPILE"
V2_READY_VALUE = "READY"
NOT_MEASURED = "미실측"
_ERROR_CHARS = 500

_T0_SLUGS = (
    "memory_collector",
    "parts_merchant",
    "missing_quest_giver",
    "ruin_gatekeeper",
    "scout_companion",
    "incinerator_keeper",
    "librarian",
    "debt_collector",
)
# The eight concepts of T0 come first, unchanged; the others differ in role, temperament and
# in what the branch depends on (reputation, an item, a faction, a title, a lie, a bribe).
_EXTRA_CONCEPTS = (
    ("ferry_pilot", "통행료 대신 소문을 받아 주지만 거짓 정보를 알아채면 배를 멈추는 나룻배 사공"),
    ("herbalist_novice", "평판이 높은 사람에게만 희귀 약초를 나눠 주는 수줍은 수습 약사"),
    ("double_agent", "경쟁 파벌 소속이라는 걸 들키면 거래를 끊고 위협하는 이중 첩자"),
    ("stubborn_smith", "전에 도운 적이 있는 플레이어의 의뢰는 값을 깎아 주는 고집 센 대장장이"),
    ("orphan_boy", "부모를 찾는다며 처음엔 경계하지만 음식을 건네면 비밀 통로를 알려 주는 고아 소년"),
    ("arena_host", "관중 앞에서 도발에 응하면 보상을 주고 거절하면 야유하는 투기장 진행자"),
    ("ruin_priest", "고해를 들어주다가 플레이어의 거짓말이 드러나면 축복을 거두는 폐허 성당의 사제"),
    ("bounty_clerk", "수배 현상금을 대신 정산해 주지만 장부에 없는 이름이면 문전박대하는 서기"),
    ("lost_android", "기억 장치가 손상돼 같은 질문을 반복하다 열쇠를 보여 주면 본래 임무를 기억해 내는 안드로이드"),
    ("checkpoint_guard", "뇌물을 제시하면 흔들리지만 상관이 보고 있으면 원칙을 지키는 검문소 경비병"),
    ("fortune_teller", "플레이어의 칭호에 따라 예언의 어조가 달라지고 거절하면 불길한 경고를 남기는 점술가"),
    ("smuggler_fence", "경비대 평판이 높으면 거래를 거부하고 낮으면 장물을 비싸게 파는 밀수 중개인"),
)
BENCH_CONCEPTS: tuple[tuple[str, str], ...] = tuple(zip(_T0_SLUGS, poc.CONCEPTS)) + _EXTRA_CONCEPTS

mask = poc.mask
read_key = poc.read_key
estimated_cost_usd = poc.estimated_cost_usd


# --- Plan ------------------------------------------------------------------------------


def planned_concepts(limit: int) -> list[tuple[int, str, str]]:
    """(index from 1, slug, concept) of the first `limit` concepts, limit clamped to 1..20."""
    limit = max(1, min(limit, HARD_CONCEPT_LIMIT))
    return [(index, slug, concept) for index, (slug, concept) in enumerate(BENCH_CONCEPTS[:limit], 1)]


def planned_modes(mode: str) -> list[str]:
    return ["v1", "v2"] if mode == "both" else [mode]


def project_world() -> poc.WorldSpec:
    return poc.default_world().model_copy(update={"project_id": PROJECT_ID})


# --- Measuring one run ----------------------------------------------------------------


def _tokens(usage: list[dict]) -> dict:
    """Totals of the successful calls of one run, input, output and thinking apart."""
    tokens = {
        "prompt": sum(item.get("prompt_token_count") or 0 for item in usage),
        "candidates": sum(item.get("candidates_token_count") or 0 for item in usage),
        "thoughts": sum(item.get("thoughts_token_count") or 0 for item in usage),
    }
    tokens["total"] = tokens["prompt"] + tokens["candidates"] + tokens["thoughts"]
    return tokens


def _error_fields(exc: BaseException, secrets: set[str]) -> dict:
    status = exc.code if isinstance(exc, errors.APIError) else None
    text = exc.message if isinstance(exc, errors.APIError) and exc.message else str(exc)
    message = mask(f"{type(exc).__name__}: {text}", secrets)[:_ERROR_CHARS]
    return {"status": "error", "error_status": status, "error": message}


def run_v1_once(index: int, slug: str, concept: str, key: str, out: Path) -> dict:
    """One concept through the v1 pipeline. The Orchestrator writes into a temporary
    directory. `model_calls` is the orchestrator's own count (it includes a call that failed);
    tokens only cover answered calls."""
    secrets = {key}
    record = {"mode": "v1", "index": index, "slug": slug, "concept": concept}
    started = time.perf_counter()
    payload = None
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, gemini_client.collect_usage() as usage:
        orchestrator = None
        try:
            orchestrator = Orchestrator(output_dir=Path(tmp))
            payload = orchestrator.execute_pipeline(GenerateNpcRequest(user_prompt=concept, client_api_key=key))
            record["status"] = "ok"
        except Exception as exc:
            record.update(_error_fields(exc, secrets))
        finally:
            if orchestrator is not None:
                orchestrator._job_executor.shutdown(wait=False)
    record["latency_s"] = round(time.perf_counter() - started, 2)
    tokens = _tokens(usage)
    record["tokens"] = tokens
    record["estimated_cost_usd"] = round(estimated_cost_usd(tokens), 6)

    qa_report = (payload or {}).get("qa_report") or {}
    metrics = (payload or {}).get("metrics") or {}
    code = (payload or {}).get("code") or ""
    record["error_status"] = record.get("error_status")
    record["error"] = record.get("error")
    record["production_readiness"] = qa_report.get("production_readiness")
    record["overall_score"] = qa_report.get("overall_score")
    record["self_healing_attempts"] = metrics.get("healing_attempts")
    record["model_calls"] = metrics.get("model_calls", len(usage)) if payload else len(usage)
    record["csharp_present"] = bool(code.strip())
    record["csharp_chars"] = len(code)
    if record["csharp_present"]:
        directory = out / "v1_cs"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{slug}.cs").write_text(mask(code, secrets), encoding="utf-8")
    return record


def export_unity_zip(store: DocumentStore, owner_id: str, project_id: str) -> UnityExport:
    """The project as the dashboard's Unity export builds it (api_v2 uses the same calls)."""
    project, revisions = store.export_project(owner_id, project_id)
    return build_unity_export(project, revisions, generated_at=datetime.now(UTC))


def run_v2_once(index: int, slug: str, concept: str, key: str, out: Path) -> dict:
    """One concept through the v2 pipeline into a temporary DocumentStore, then the Unity zip.
    `retries` counts the times the model was asked again after an unusable answer."""
    secrets = {key}
    record = {"mode": "v2", "index": index, "slug": slug, "concept": concept, "zip_exported": False}
    started = time.perf_counter()
    result = None
    exception = None
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        store = DocumentStore(Path(tmp))
        with gemini_client.collect_usage() as usage:
            try:
                store.create_project(OWNER_ID, project_world(), f"bench {slug}")
                result = run_generate_npc_pipeline(store, OWNER_ID, PROJECT_ID, concept, api_key=key)
                record["status"] = "ok"
            except Exception as exc:
                exception = exc
                record.update(_error_fields(exc, secrets))
                record["error_code"] = failure_of(exc)[0]
        if result is not None:
            try:
                export = export_unity_zip(store, OWNER_ID, PROJECT_ID)
                if export.manifest.get("npcs"):
                    directory = out / "v2_exports"
                    directory.mkdir(parents=True, exist_ok=True)
                    (directory / f"{slug}.zip").write_bytes(export.content)
                    record["zip_exported"] = True
                else:
                    record["export_error"] = "the zip holds no NPC"
            except Exception as exc:
                record["export_error"] = _error_fields(exc, secrets)["error"]
    record["latency_s"] = round(time.perf_counter() - started, 2)
    tokens = _tokens(usage)
    record["tokens"] = tokens
    record["estimated_cost_usd"] = round(estimated_cost_usd(tokens), 6)

    report = (result or {}).get("validation") or {}
    metrics = (result or {}).get("metrics") or {}
    if result is not None:
        model_calls = metrics.get("model_calls", len(usage))
    else:
        model_calls = exception.model_calls if isinstance(exception, GenerationFailed) else len(usage)
    record.setdefault("error_code", None)
    record.setdefault("error_status", None)
    record.setdefault("error", None)
    record["production_readiness"] = report.get("production_readiness")
    record["overall_score"] = report.get("overall_score")
    record["issue_count"] = report.get("issue_count")
    record["budget_overrun"] = bool(metrics.get("budget_overrun"))
    record["model_calls"] = model_calls
    record["retries"] = max(model_calls - 1, 0)
    record["normalize_notes_count"] = metrics.get("auto_set_state", 0)
    return record


# --- Summary and report ----------------------------------------------------------------


def _mean(values: list[float], digits: int = 6) -> float | None:
    return round(sum(values) / len(values), digits) if values else None


def _summarize_mode(mode: str, records: list[dict], stopped: str) -> dict:
    calls = len(records)
    ready_value = V1_READY_VALUE if mode == "v1" else V2_READY_VALUE
    readiness = [record.get("production_readiness") for record in records]
    ready = sum(value == ready_value for value in readiness)
    failed = sum(
        record["status"] == "error" or record.get("production_readiness") == "FAILED" for record in records
    )
    summary = {
        "calls": calls,
        "succeeded": sum(record["status"] == "ok" for record in records),
        "ready_definition": f"production_readiness == {ready_value}",
        "ready_count": ready,
        "ready_rate": round(ready / calls, 4) if calls else None,
        "needs_review_count": sum(value == "NEEDS_REVIEW" for value in readiness),
        "failed_or_error_count": failed,
        "avg_model_calls": _mean([record.get("model_calls") or 0 for record in records], 3),
        "avg_prompt_tokens": _mean([(record.get("tokens") or {}).get("prompt") or 0 for record in records], 1),
        "avg_output_tokens": _mean([(record.get("tokens") or {}).get("candidates") or 0 for record in records], 1),
        "avg_thought_tokens": _mean([(record.get("tokens") or {}).get("thoughts") or 0 for record in records], 1),
        "median_latency_s": round(statistics.median(r.get("latency_s") or 0 for r in records), 2) if calls else None,
        "avg_estimated_cost_usd": _mean([record.get("estimated_cost_usd") or 0 for record in records]),
        "stopped": stopped,
    }
    if mode == "v1":
        summary["csharp_generated_count"] = sum(bool(record.get("csharp_present")) for record in records)
    else:
        summary["zip_exported_count"] = sum(bool(record.get("zip_exported")) for record in records)
    return summary


def summarize(records: list[dict], stopped: str = "completed") -> dict:
    """One row per mode that has records. Averages are over every run of the mode, a failed
    one included (its tokens and calls count, a missing figure counts as zero)."""
    return {
        mode: _summarize_mode(mode, [record for record in records if record["mode"] == mode], stopped)
        for mode in ("v1", "v2")
        if any(record["mode"] == mode for record in records)
    }


def _percent(summary: dict) -> str:
    if not summary["calls"]:
        return "-"
    return f"{summary['ready_rate'] * 100:.0f}% ({summary['ready_count']}/{summary['calls']})"


def _cell(value) -> str:
    if value is None:
        return "-"
    return str(value).replace("|", "/").replace("\n", " ")


def render_markdown_report(result: dict, secrets: set[str] | None = None) -> str:
    """The measured v1 and v2 figures as Markdown, and what was not measured."""
    summary = result.get("summary") or summarize(result["records"], result.get("stopped", "completed"))
    v1, v2 = summary.get("v1"), summary.get("v2")
    model = result.get("model") or gemini_client.DEFAULT_MODEL
    saved_v1 = (
        f"v1 C# 아티팩트 저장 완료 {v1['csharp_generated_count']}건: `v1_cs/<slug>.cs`, "
        "Unity Editor/T11 일괄 컴파일 실행 후 채울 항목"
        if v1 and v1["csharp_generated_count"]
        else "저장된 v1 C# 없음"
    )
    saved_v2 = (
        f"v2 zip 저장 완료 {v2['zip_exported_count']}건: `v2_exports/<slug>.zip`, Unity Editor 임포트 실행 후 채울 항목"
        if v2 and v2["zip_exported_count"]
        else "저장된 v2 zip 없음"
    )
    lines = [
        "# v1 vs v2 벤치마크 (T13)",
        "",
        f"- 모델: `{model}`",
        f"- 컨셉 수: {result.get('concepts', '-')} / 중단 사유: {result.get('stopped', '-')}",
        f"- 비용 추정 단가(USD/100만 토큰): 입력 {poc.INPUT_USD_PER_MILLION}, 출력(thinking 포함) {poc.OUTPUT_USD_PER_MILLION}",
        "",
        "## 요약",
        "",
        "| 항목 | v1 | v2 |",
        "|---|---|---|",
    ]

    def row(label: str, name: str, fmt=_cell) -> None:
        lines.append(f"| {label} | {fmt(v1[name]) if v1 else '-'} | {fmt(v2[name]) if v2 else '-'} |")

    row("실행 수", "calls")
    row("성공(오류 없이 완료)", "succeeded")
    lines.append(
        f"| READY 비율 | {_percent(v1) if v1 else '-'} | {_percent(v2) if v2 else '-'} |"
    )
    row("NEEDS_REVIEW", "needs_review_count")
    row("FAILED 또는 오류", "failed_or_error_count")
    lines.append(f"| C# 생성 건수 | {_cell(v1['csharp_generated_count']) if v1 else '-'} | - |")
    lines.append(f"| Unity zip export 건수 | - | {_cell(v2['zip_exported_count']) if v2 else '-'} |")
    row("평균 LLM 호출 수", "avg_model_calls")
    row("평균 입력 토큰", "avg_prompt_tokens")
    row("평균 출력 토큰", "avg_output_tokens")
    row("평균 thinking 토큰", "avg_thought_tokens")
    row("중앙 지연(s)", "median_latency_s")
    row("평균 추정 비용(USD)", "avg_estimated_cost_usd")
    lines += [
        "",
        "READY 기준: v1은 정적 QA의 최고 등급 `NEEDS_UNITY_COMPILE`(Unity 컴파일 미검증), v2는 검증 `READY`. "
        "두 값은 같은 보증이 아니다.",
        "",
        "## 미실측",
        "",
        "| 항목 | 상태 |",
        "|---|---|",
        f"| v1 C#의 Unity 컴파일 성공률 | {NOT_MEASURED} ({saved_v1}) |",
        f"| v2 Unity 임포트 성공률 | {NOT_MEASURED} ({saved_v2}) |",
        "",
        "## 실행별 결과",
        "",
        "| # | 모드 | slug | 상태 | readiness | 점수 | 호출 | 토큰(입력/출력/thinking) | 지연(s) | 비용(USD) | 오류 코드 |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for record in result["records"]:
        tokens = record.get("tokens") or {}
        figures = "/".join(str(tokens.get(name, 0)) for name in ("prompt", "candidates", "thoughts"))
        lines.append(
            "| " + " | ".join(
                _cell(value)
                for value in (
                    record["index"], record["mode"], record["slug"], record["status"],
                    record.get("production_readiness"), record.get("overall_score"), record.get("model_calls"),
                    figures, record.get("latency_s"), record.get("estimated_cost_usd"),
                    record.get("error_status") or record.get("error_code"),
                )
            ) + " |"
        )
    return mask("\n".join(lines) + "\n", secrets or set())


# --- Run -------------------------------------------------------------------------------


def _stop_reason(record: dict) -> str | None:
    status = record.get("error_status")
    if status == 429:
        return "stopped at the first 429 (quota)"
    if status in (401, 403):
        return f"stopped: the API rejected the key or request ({status})"
    return None


def _save(out: Path, result: dict, secrets: set[str]) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(mask(json.dumps(result, ensure_ascii=False, indent=2), secrets), encoding="utf-8")


def run(concepts: list[tuple[int, str, str]], modes: list[str], key: str, out: Path, report=print) -> dict:
    """Measure each concept in each mode, v1 before v2. results.json is saved after every
    run, so a stop (or a crash) loses nothing."""
    secrets = {key}
    runners = {"v1": run_v1_once, "v2": run_v2_once}
    records: list[dict] = []
    stopped = "completed"
    result = {"stopped": stopped, "model": gemini_client.get_model_name(), "concepts": len(concepts), "records": records}
    for index, slug, concept in concepts:
        for mode in modes:
            record = runners[mode](index, slug, concept, key, out)
            records.append(record)
            report(mask(
                f"{index:2d}/{len(concepts)} {mode} {slug:20} status={record['status']} "
                f"ready={record.get('production_readiness') or '-'} calls={record.get('model_calls')} "
                f"{record.get('latency_s')}s cost=${record.get('estimated_cost_usd')}", secrets))
            reason = _stop_reason(record)
            if reason:
                stopped = reason
            result["stopped"] = stopped
            result["summary"] = summarize(records, stopped)
            _save(out, result, secrets)
            if reason:
                return result
    result["summary"] = summarize(records, stopped)
    _save(out, result, secrets)
    return result


def print_plan(concepts: list[tuple[int, str, str]], modes: list[str], out: Path, report_path: Path | None) -> None:
    print(f"Dry run: nothing is sent and no key is read. --live would measure {len(concepts)} concepts in "
          f"mode(s) {', '.join(modes)} (limit {HARD_CONCEPT_LIMIT}).")
    for index, slug, concept in concepts:
        print(f"  {index:2d} {slug:20} {concept}")
    print(f"Estimated artifacts under {out}:")
    print("  results.json (saved after every run)")
    if "v1" in modes:
        print(f"  v1_cs/<slug>.cs      x up to {len(concepts)}  (for the Unity batch compile, T11)")
    if "v2" in modes:
        print(f"  v2_exports/<slug>.zip x up to {len(concepts)}")
    if report_path:
        print(f"  {report_path} (Markdown report, written by --live)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--live", action="store_true", help="really call the API (costs money)")
    parser.add_argument("--env-file", type=Path, help="file to read GEMINI_API_KEY from")
    parser.add_argument("--out", type=Path, default=Path("outputs/bench_v1_v2"), help="directory for results")
    parser.add_argument("--mode", choices=MODES, default="both")
    parser.add_argument("--limit", type=int, default=HARD_CONCEPT_LIMIT, help="concepts to run, clamped to 1..20")
    parser.add_argument("--write-report", type=Path, help="write the Markdown summary here (--live only)")
    arguments = parser.parse_args(argv)
    concepts = planned_concepts(arguments.limit)
    modes = planned_modes(arguments.mode)

    if not arguments.live:
        print_plan(concepts, modes, arguments.out, arguments.write_report)
        return 0

    key = read_key(arguments.env_file)
    if not key:
        print("No GEMINI_API_KEY found in the environment or --env-file. Nothing was sent.")
        return 2
    result = run(concepts, modes, key, arguments.out)
    if arguments.write_report:
        arguments.write_report.parent.mkdir(parents=True, exist_ok=True)
        arguments.write_report.write_text(render_markdown_report(result, {key}), encoding="utf-8")
    print(f"\n{result['stopped']}; {len(result['records'])} runs. Results: {arguments.out / 'results.json'}")
    print(mask(json.dumps(result["summary"], ensure_ascii=False, indent=2), {key}))
    return 0 if result["stopped"] == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
