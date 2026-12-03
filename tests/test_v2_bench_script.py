"""The T13 benchmark script's plan, measuring, summary and safety rules, with no network call."""

import contextlib
import io
import json
import os
import re
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from google.genai import errors

import gemini_client
from agents.generate import GenerationFailed
from npcdoc.models import NpcDocument
from scripts import bench_v1_v2 as bench
from scripts import poc_gemini_schema as poc
from tests.v2_fixtures import npc_data


FAKE_KEY = "AIza" + "k" * 35
OTHER_KEY = "AIza" + "z" * 35
REPO = Path(__file__).resolve().parent.parent
TOKENS = {"prompt": 1000, "candidates": 500, "thoughts": 500}
# 1000 input and 500 + 500 output (answer and thinking) tokens.
RUN_COST = 1000 * 0.30 / 1_000_000 + 1000 * 2.50 / 1_000_000


def api_error(code: int, message: str = "refused") -> errors.APIError:
    return errors.APIError(code, {"error": {"code": code, "message": message, "status": "X"}})


def record_usage(prompt=1000, candidates=500, thoughts=500) -> None:
    """What gemini_client does after one answered call."""
    metadata = SimpleNamespace(
        prompt_token_count=prompt, candidates_token_count=candidates, thoughts_token_count=thoughts
    )
    gemini_client._record_usage(SimpleNamespace(usage_metadata=metadata, model_version="m"))


def v1_payload(readiness="NEEDS_UNITY_COMPILE", score=100, calls=3, healing=0, code="public class Npc {}") -> dict:
    return {
        "qa_report": {"production_readiness": readiness, "overall_score": score},
        "metrics": {"model_calls": calls, "healing_attempts": healing},
        "code": code,
    }


def v2_result(readiness="READY", calls=1, overrun=None) -> dict:
    return {
        "npc_id": "guard_kim",
        "validation": {"production_readiness": readiness, "overall_score": 100, "issue_count": 0},
        "metrics": {"model_calls": calls, "auto_set_state": 2, "budget_overrun": overrun or {}},
    }


def zip_export() -> SimpleNamespace:
    return SimpleNamespace(content=b"PK-fake", manifest={"npcs": [{"npc_id": "guard_kim"}]})


class BenchCase(unittest.TestCase):
    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.tmp = Path(tmpdir.name)
        self.out = self.tmp / "out"
        self.orchestrator_dirs = []
        self.v1_prompts = []
        self.v2_concepts = []
        for target in (patch("orchestrator.load_env_file"), patch.dict(os.environ, {}, clear=True)):
            target.start()
            self.addCleanup(target.stop)

    def live(self, v1, v2, *arguments, export=None):
        """main(--live ...) with the two generators replaced by `v1(prompt)` and `v2(concept)`.
        Returns (exit code, printed text)."""
        test = self

        def execute_pipeline(orchestrator, request, progress_callback=None, owner_id=None):
            test.orchestrator_dirs.append(orchestrator.output_dir)
            test.v1_prompts.append(request.user_prompt)
            return v1(request.user_prompt)

        def pipeline(store, owner_id, project_id, concept, **options):
            test.v2_concepts.append(concept)
            self.assertEqual(options["api_key"], FAKE_KEY)
            return v2(concept)

        os.environ["GEMINI_API_KEY"] = FAKE_KEY
        output = io.StringIO()
        with patch.object(bench.Orchestrator, "execute_pipeline", execute_pipeline), patch.object(
            bench, "run_generate_npc_pipeline", pipeline
        ), patch.object(bench, "export_unity_zip", export or (lambda *args: zip_export())), contextlib.redirect_stdout(
            output
        ):
            code = bench.main(["--live", "--out", str(self.out), *arguments])
        return code, output.getvalue()

    def results(self) -> dict:
        return json.loads((self.out / "results.json").read_text(encoding="utf-8"))


class DatasetTests(unittest.TestCase):
    def test_there_are_twenty_distinct_concepts_that_start_with_the_t0_ones(self):
        slugs = [slug for slug, _ in bench.BENCH_CONCEPTS]
        concepts = [concept for _, concept in bench.BENCH_CONCEPTS]

        self.assertEqual(bench.HARD_CONCEPT_LIMIT, 20)
        self.assertEqual(len(bench.BENCH_CONCEPTS), 20)
        self.assertEqual(len(set(slugs)), 20)
        self.assertEqual(len(set(concepts)), 20)
        self.assertTrue(all(concept.strip() for concept in concepts))
        # A slug is a file name.
        self.assertTrue(all(re.fullmatch(r"[a-z][a-z0-9_]*", slug) for slug in slugs))
        self.assertEqual(concepts[: len(poc.CONCEPTS)], poc.CONCEPTS)

    def test_the_limit_is_clamped_to_one_through_twenty(self):
        self.assertEqual(len(bench.planned_concepts(0)), 1)
        self.assertEqual(len(bench.planned_concepts(-5)), 1)
        self.assertEqual(len(bench.planned_concepts(7)), 7)
        self.assertEqual(len(bench.planned_concepts(999)), 20)


class SafetyTests(BenchCase):
    def test_without_live_nothing_is_sent_read_or_written(self):
        output = io.StringIO()
        report = self.tmp / "report.md"
        guards = {
            "Orchestrator": patch.object(bench, "Orchestrator", side_effect=AssertionError("no orchestrator")),
            "pipeline": patch.object(bench, "run_generate_npc_pipeline", side_effect=AssertionError("no v2")),
            "client": patch.object(gemini_client.genai, "Client", side_effect=AssertionError("no client")),
            "key": patch.object(bench, "read_key", side_effect=AssertionError("no key file")),
            "export": patch.object(bench, "export_unity_zip", side_effect=AssertionError("no export")),
        }
        with contextlib.ExitStack() as stack, contextlib.redirect_stdout(output):
            for guard in guards.values():
                stack.enter_context(guard)
            code = bench.main(["--out", str(self.out), "--write-report", str(report)])
            limited = bench.main(["--out", str(self.out), "--mode", "v2", "--limit", "3"])

        text = output.getvalue()
        self.assertEqual((code, limited), (0, 0))
        self.assertIn("Dry run", text)
        for slug, _ in bench.BENCH_CONCEPTS:
            self.assertIn(slug, text)
        self.assertIn("v1_cs/<slug>.cs", text)
        self.assertIn("v2_exports/<slug>.zip", text)
        self.assertFalse(self.out.exists())
        self.assertFalse(report.exists())
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_live_without_a_key_exits_2_and_sends_nothing(self):
        output = io.StringIO()
        with patch.object(bench, "Orchestrator", side_effect=AssertionError("no orchestrator")), patch.object(
            bench, "run_generate_npc_pipeline", side_effect=AssertionError("no v2")
        ), patch.object(gemini_client.genai, "Client", side_effect=AssertionError("no client")), contextlib.redirect_stdout(
            output
        ):
            code = bench.main(["--live", "--env-file", str(self.tmp / "missing.env"), "--out", str(self.out)])

        self.assertEqual(code, 2)
        self.assertIn("Nothing was sent", output.getvalue())
        self.assertFalse(self.out.exists())

    def test_the_key_comes_from_the_env_file_when_the_environment_has_none(self):
        env_file = self.tmp / "key.env"
        env_file.write_text(f"GEMINI_API_KEY={FAKE_KEY}\n", encoding="utf-8")
        output = io.StringIO()
        with patch.object(bench, "run", return_value={"stopped": "completed", "records": [], "summary": {}}) as run, (
            contextlib.redirect_stdout(output)
        ):
            code = bench.main(["--live", "--env-file", str(env_file), "--limit", "1"])

        self.assertEqual(code, 0)
        self.assertEqual(run.call_args.args[2], FAKE_KEY)


class EndToEndTests(BenchCase):
    def scenario(self):
        """Concept 1: v1 passes the static QA at once, v2 is READY. Concept 2: v1 needs a review
        after a healing round, v2 never gets a valid document."""
        first = bench.BENCH_CONCEPTS[0][1]

        def v1(prompt):
            record_usage()
            if prompt == first:
                return v1_payload(calls=3)
            return v1_payload("NEEDS_REVIEW", 80, calls=4, healing=1)

        def v2(concept):
            record_usage()
            if concept == first:
                return v2_result(calls=2, overrun={"nodes": {"limit": 8, "actual": 9}})
            raise GenerationFailed("never valid", 3)

        return v1, v2

    def test_both_modes_write_results_artifacts_and_an_exact_summary(self):
        code, printed = self.live(*self.scenario(), "--mode", "both", "--limit", "2")

        result = self.results()
        v1_records = [r for r in result["records"] if r["mode"] == "v1"]
        v2_records = [r for r in result["records"] if r["mode"] == "v2"]
        self.assertEqual(code, 0)
        self.assertEqual(result["stopped"], "completed")
        self.assertEqual([(r["mode"], r["slug"]) for r in result["records"]], [
            ("v1", "memory_collector"), ("v2", "memory_collector"), ("v1", "parts_merchant"), ("v2", "parts_merchant")
        ])
        self.assertEqual(self.v1_prompts, [concept for _, concept in bench.BENCH_CONCEPTS[:2]])
        self.assertEqual(sorted(path.name for path in (self.out / "v1_cs").iterdir()),
                         ["memory_collector.cs", "parts_merchant.cs"])
        # Only the NPC that was generated has a zip.
        self.assertEqual([path.name for path in (self.out / "v2_exports").iterdir()], ["memory_collector.zip"])

        self.assertEqual(
            {name: v1_records[0][name] for name in ("status", "production_readiness", "overall_score",
                                                      "self_healing_attempts", "csharp_present", "csharp_chars",
                                                      "model_calls", "tokens")},
            {"status": "ok", "production_readiness": "NEEDS_UNITY_COMPILE", "overall_score": 100,
             "self_healing_attempts": 0, "csharp_present": True, "csharp_chars": len("public class Npc {}"),
             "model_calls": 3, "tokens": {**TOKENS, "total": 2000}},
        )
        self.assertEqual(v1_records[1]["self_healing_attempts"], 1)
        failed = v2_records[1]
        self.assertEqual((failed["status"], failed["error_code"], failed["model_calls"], failed["retries"]),
                         ("error", "generation_failed", 3, 2))
        self.assertFalse(failed["zip_exported"])
        self.assertEqual(failed["tokens"], {**TOKENS, "total": 2000})
        done = v2_records[0]
        self.assertEqual(
            (done["production_readiness"], done["issue_count"], done["budget_overrun"], done["retries"],
             done["normalize_notes_count"], done["zip_exported"]),
            ("READY", 0, True, 1, 2, True),
        )
        self.assertAlmostEqual(done["estimated_cost_usd"], RUN_COST, places=6)

        v1_summary, v2_summary = result["summary"]["v1"], result["summary"]["v2"]
        self.assertEqual((v1_summary["calls"], v1_summary["succeeded"], v1_summary["ready_count"]), (2, 2, 1))
        self.assertEqual((v1_summary["ready_rate"], v1_summary["needs_review_count"]), (0.5, 1))
        self.assertEqual((v1_summary["avg_model_calls"], v1_summary["csharp_generated_count"]), (3.5, 2))
        self.assertEqual((v2_summary["calls"], v2_summary["succeeded"], v2_summary["ready_count"]), (2, 1, 1))
        self.assertEqual((v2_summary["ready_rate"], v2_summary["failed_or_error_count"]), (0.5, 1))
        self.assertEqual((v2_summary["avg_model_calls"], v2_summary["zip_exported_count"]), (2.5, 1))
        for summary in (v1_summary, v2_summary):
            self.assertEqual(
                (summary["avg_prompt_tokens"], summary["avg_output_tokens"], summary["avg_thought_tokens"]),
                (1000, 500, 500))
            self.assertAlmostEqual(summary["avg_estimated_cost_usd"], RUN_COST, places=6)
            self.assertEqual(summary["stopped"], "completed")
        self.assertIn("2/2", printed)

    def test_v1_runs_in_a_temporary_directory_not_in_the_repository(self):
        self.live(*self.scenario(), "--mode", "v1", "--limit", "2")

        self.assertEqual(len(self.orchestrator_dirs), 2)
        self.assertNotEqual(self.orchestrator_dirs[0], self.orchestrator_dirs[1])
        for directory in self.orchestrator_dirs:
            self.assertNotIn(REPO, directory.parents)
            self.assertFalse(directory.exists(), "the temporary directory is removed after the run")
        self.assertEqual(self.v2_concepts, [])
        self.assertFalse((self.out / "v2_exports").exists())

    def test_a_v1_run_that_fails_keeps_its_tokens_and_the_error(self):
        def v1(prompt):
            record_usage()
            raise api_error(500, "backend broke")

        code, _ = self.live(v1, lambda concept: v2_result(), "--mode", "v1", "--limit", "2")

        records = self.results()["records"]
        self.assertEqual(code, 0, "a 500 does not stop the run")
        self.assertEqual(len(records), 2)
        self.assertEqual((records[0]["status"], records[0]["error_status"], records[0]["model_calls"]), ("error", 500, 1))
        self.assertIn("backend broke", records[0]["error"])
        self.assertFalse(records[0]["csharp_present"])
        self.assertEqual(self.results()["summary"]["v1"]["failed_or_error_count"], 2)
        self.assertFalse((self.out / "v1_cs").exists())

    def test_neither_the_key_nor_a_key_shaped_string_reaches_any_output(self):
        report = self.tmp / "report.md"

        def v1(prompt):
            record_usage()
            raise api_error(500, f"echo {FAKE_KEY}")

        def v2(concept):
            record_usage()
            raise RuntimeError(f"transport echoed {OTHER_KEY} and {FAKE_KEY}")

        code, printed = self.live(v1, v2, "--limit", "2", "--write-report", str(report))

        written = "".join(path.read_text(encoding="utf-8") for path in self.out.rglob("*") if path.is_file())
        for text in (printed, written, report.read_text(encoding="utf-8")):
            self.assertNotIn(FAKE_KEY, text)
            self.assertNotIn(OTHER_KEY, text)
        self.assertIn("[REDACTED]", self.results()["records"][0]["error"])
        self.assertIn("[REDACTED]", self.results()["records"][1]["error"])

    def test_a_key_in_the_generated_csharp_is_masked_in_the_file(self):
        self.live(lambda prompt: v1_payload(code=f'const string k = "{FAKE_KEY}";'), lambda concept: v2_result(),
                  "--mode", "v1", "--limit", "1")

        saved = (self.out / "v1_cs" / "memory_collector.cs").read_text(encoding="utf-8")
        self.assertNotIn(FAKE_KEY, saved)
        self.assertIn("[REDACTED]", saved)

    def test_an_export_that_fails_is_recorded_without_losing_the_generation(self):
        def broken(*args):
            raise ValueError("the id is not a file name")

        self.live(lambda prompt: v1_payload(), lambda concept: v2_result(), "--mode", "v2", "--limit", "1",
                  export=broken)

        record = self.results()["records"][0]
        self.assertEqual((record["status"], record["zip_exported"]), ("ok", False))
        self.assertIn("not a file name", record["export_error"])
        self.assertEqual(self.results()["summary"]["v2"]["zip_exported_count"], 0)
        self.assertFalse((self.out / "v2_exports").exists())

    def test_the_real_export_zip_of_a_stored_npc_is_saved(self):
        document = NpcDocument.model_validate(
            {**npc_data(), "profile": {**npc_data()["profile"], "faction": "wardens"}}
        )

        def pipeline(store, owner_id, project_id, concept, **options):
            record_usage()
            store.create_npc(owner_id, project_id, document, reason="generated")
            return v2_result()

        os.environ["GEMINI_API_KEY"] = FAKE_KEY
        with patch.object(bench, "run_generate_npc_pipeline", pipeline), contextlib.redirect_stdout(io.StringIO()):
            bench.main(["--live", "--out", str(self.out), "--mode", "v2", "--limit", "1"])

        record = self.results()["records"][0]
        self.assertTrue(record["zip_exported"], record.get("export_error"))
        with zipfile.ZipFile(self.out / "v2_exports" / "memory_collector.zip") as archive:
            names = archive.namelist()
        self.assertTrue(any(name.endswith("guard_kim.npc.json") for name in names), names)
        self.assertTrue(any(name.endswith("npcsim-manifest.json") for name in names))


class StopTests(BenchCase):
    def test_the_first_quota_or_rejection_stops_the_run_and_keeps_earlier_results(self):
        for code in (429, 401, 403):
            with self.subTest(code=code):
                self.v1_prompts.clear()
                self.v2_concepts.clear()
                second = bench.BENCH_CONCEPTS[1][1]

                def v1(prompt):
                    record_usage()
                    if prompt == second:
                        raise api_error(code, f"refused for {FAKE_KEY}")
                    return v1_payload()

                exit_code, printed = self.live(v1, lambda concept: v2_result(), "--limit", "5")

                result = self.results()
                self.assertEqual(exit_code, 1)
                self.assertIn(str(code), result["stopped"])
                self.assertEqual([(r["mode"], r["slug"], r["status"]) for r in result["records"]], [
                    ("v1", "memory_collector", "ok"), ("v2", "memory_collector", "ok"),
                    ("v1", "parts_merchant", "error")])
                self.assertEqual(result["records"][2]["error_status"], code)
                self.assertEqual((len(self.v1_prompts), len(self.v2_concepts)), (2, 1))
                self.assertEqual(result["summary"]["v1"]["stopped"], result["stopped"])
                self.assertNotIn(FAKE_KEY, printed + json.dumps(result))
                self.assertIn(result["stopped"], printed)

    def test_a_v2_rejection_stops_before_the_next_concept(self):
        def v2(concept):
            record_usage()
            raise api_error(403)

        code, _ = self.live(lambda prompt: v1_payload(), v2, "--limit", "4")

        result = self.results()
        self.assertEqual(code, 1)
        self.assertEqual([(r["mode"], r["status"]) for r in result["records"]], [("v1", "ok"), ("v2", "error")])
        self.assertEqual(result["records"][1]["error_code"], "api_rejected")
        self.assertIn("403", result["stopped"])

    def test_results_are_saved_after_every_run(self):
        seen = []

        def v2(concept):
            path = self.out / "results.json"
            seen.append(len(json.loads(path.read_text(encoding="utf-8"))["records"]) if path.exists() else 0)
            return v2_result()

        self.live(lambda prompt: v1_payload(), v2, "--limit", "3")

        self.assertEqual(seen, [1, 3, 5])


class SummaryTests(unittest.TestCase):
    def test_the_cost_counts_thinking_tokens_at_the_output_price(self):
        tokens = {"prompt": 1000, "candidates": 500, "thoughts": 500}
        self.assertAlmostEqual(bench.estimated_cost_usd(tokens), 0.0028, places=9)
        self.assertAlmostEqual(bench.estimated_cost_usd({"prompt": 0, "candidates": 0, "thoughts": 1_000_000}),
                               poc.OUTPUT_USD_PER_MILLION)

    def test_each_mode_is_summarized_from_its_own_records(self):
        def record(mode, readiness, calls, latency, cost, **extra):
            return {"mode": mode, "status": "ok", "production_readiness": readiness, "model_calls": calls,
                    "latency_s": latency, "estimated_cost_usd": cost,
                    "tokens": {"prompt": 100 * calls, "candidates": 10, "thoughts": 30}, **extra}

        records = [
            record("v1", "NEEDS_UNITY_COMPILE", 3, 10.0, 0.002, csharp_present=True),
            record("v1", "FAILED", 4, 30.0, 0.004, csharp_present=False),
            {**record("v1", None, 1, 5.0, 0.001, csharp_present=False), "status": "error"},
            record("v2", "READY", 1, 4.0, 0.001, zip_exported=True),
            record("v2", "NEEDS_REVIEW", 2, 6.0, 0.003, zip_exported=True),
        ]

        summary = bench.summarize(records, "stopped: test")

        v1, v2 = summary["v1"], summary["v2"]
        self.assertEqual((v1["calls"], v1["succeeded"], v1["ready_count"], v1["ready_rate"]), (3, 2, 1, 0.3333))
        self.assertEqual((v1["needs_review_count"], v1["failed_or_error_count"]), (0, 2))
        self.assertEqual((v1["avg_model_calls"], v1["median_latency_s"], v1["csharp_generated_count"]), (2.667, 10.0, 1))
        self.assertAlmostEqual(v1["avg_estimated_cost_usd"], 0.002333, places=6)
        self.assertEqual((v1["avg_prompt_tokens"], v1["avg_output_tokens"], v1["avg_thought_tokens"]), (266.7, 10, 30))
        self.assertEqual((v2["ready_count"], v2["ready_rate"], v2["needs_review_count"]), (1, 0.5, 1))
        self.assertEqual((v2["zip_exported_count"], v2["median_latency_s"], v2["stopped"]), (2, 5.0, "stopped: test"))
        self.assertNotIn("zip_exported_count", v1)
        self.assertNotIn("csharp_generated_count", v2)
        self.assertEqual(set(bench.summarize(records[3:])), {"v2"})
        self.assertEqual(bench.summarize([]), {})


class ReportTests(BenchCase):
    def render(self, v1, v2, *arguments) -> str:
        self.live(v1, v2, *arguments)
        return bench.render_markdown_report(self.results())

    def test_the_report_shows_the_measured_figures_and_what_was_not_measured(self):
        first = bench.BENCH_CONCEPTS[0][1]

        def v1(prompt):
            record_usage()
            return v1_payload() if prompt == first else v1_payload("NEEDS_REVIEW", 80, calls=4)

        def v2(concept):
            record_usage()
            return v2_result(calls=2)

        text = self.render(v1, v2, "--limit", "2")

        self.assertIn("| READY 비율 | 50% (1/2) | 100% (2/2) |", text)
        self.assertIn("| 평균 LLM 호출 수 | 3.5 | 2.0 |", text)
        self.assertIn("| 평균 thinking 토큰 | 500.0 | 500.0 |", text)
        self.assertIn(f"| 평균 추정 비용(USD) | {round(RUN_COST, 6)} | {round(RUN_COST, 6)} |", text)
        self.assertIn("| C# 생성 건수 | 2 | - |", text)
        self.assertIn("| Unity zip export 건수 | - | 2 |", text)
        compile_row = next(line for line in text.splitlines() if "Unity 컴파일 성공률" in line)
        self.assertIn("미실측 (v1 C# 아티팩트 저장 완료 2건", compile_row)
        self.assertNotRegex(compile_row, r"\d+%")
        self.assertIn("NEEDS_UNITY_COMPILE", text)
        self.assertIn("memory_collector", text)

    def test_nothing_is_claimed_as_saved_when_no_artifact_exists(self):
        def v1(prompt):
            raise api_error(500)

        def v2(concept):
            raise api_error(500)

        text = self.render(v1, v2, "--limit", "1")

        self.assertIn("미실측 (저장된 v1 C# 없음)", text)
        self.assertIn("미실측 (저장된 v2 zip 없음)", text)
        self.assertNotIn("저장 완료", text)

    def test_a_single_mode_leaves_the_other_column_empty(self):
        text = self.render(lambda prompt: v1_payload(), lambda concept: v2_result(), "--mode", "v1", "--limit", "1")

        self.assertIn("| 실행 수 | 1 | - |", text)
        self.assertIn("저장된 v2 zip 없음", text)

    def test_a_table_cell_cannot_break_the_table(self):
        def v2(concept):
            raise RuntimeError("a|b\nc")

        self.live(lambda prompt: v1_payload(), v2, "--limit", "1")
        result = self.results()
        result["records"][1]["error_code"] = "x|y"
        result["records"][1]["error_status"] = None

        text = bench.render_markdown_report(result)

        self.assertIn("| x/y |", text)


if __name__ == "__main__":
    unittest.main()
