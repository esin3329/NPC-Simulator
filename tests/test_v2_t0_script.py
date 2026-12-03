"""The T0 script's plan, branching and safety rules, checked without any network call."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from google.genai import errors, types

import gemini_client
from agents.generate import budget_text
from npcdoc.gemini_schema import DEFAULT_BUDGET
from npcdoc.models import WorldSpec
from scripts import poc_gemini_schema as poc
from tests.v2_fixtures import node


FAKE_KEY = "AIza" + "k" * 35
# What the mocked server accepts: a schema with more World Spec enum names than this gets a 400.
SERVER_ENUM_LIMIT = 200


def good_response(tags=(), state="Trusting") -> str:
    return json.dumps(
        {
            "profile": {
                "system_name": "keeper",
                "display_name": "수집가",
                "personality_tags": list(tags),
                "faction": "wardens",
            },
            "root_node": "root",
            "nodes": [
                node("root", [{"id": "a", "text": "묻는다", "next_node_id": "end", "effects": []}]),
                node("end", state=state, is_end=True),
            ],
        },
        ensure_ascii=False,
    )


def api_error(code: int, message: str = "refused") -> errors.APIError:
    return errors.APIError(code, {"error": {"code": code, "message": message, "status": "X"}})


class FakeClient:
    """Answers with the given outcomes in turn, repeating the last one. `decide(kwargs)` may
    answer first (an outcome, or None to fall through to the list). `served` is the
    model_version of every answer; `tokens` and `finish_reason` fill the usage metadata."""

    def __init__(self, *outcomes, served="served-version", decide=None, tokens=None, finish_reason=None):
        self.outcomes = list(outcomes)
        self.served = served
        self.decide = decide
        self.tokens = tokens or {name: 10 for name in ("prompt", "candidates", "thoughts", "total")}
        self.finish_reason = finish_reason
        self.calls = 0
        self.requests = []
        self.models = self

    def generate_content(self, **kwargs):
        self.calls += 1
        self.requests.append(kwargs)
        outcome = self.decide(kwargs) if self.decide else None
        if outcome is None:
            outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome
        usage = type("Usage", (), {f"{name}_token_count": count for name, count in self.tokens.items()})
        candidates = [type("Candidate", (), {"finish_reason": self.finish_reason})()] if self.finish_reason else []
        fields = {"text": outcome, "usage_metadata": usage, "candidates": candidates, "model_version": self.served}
        return type("Response", (), fields)()


def is_max_world(request) -> bool:
    return "prj_t0_max" in request["contents"]


def server_with_enum_limit(request):
    """400 for the max World Spec when its schema holds more enum names than SERVER_ENUM_LIMIT."""
    if is_max_world(request) and poc.count_enum_values(request["config"].response_schema) > SERVER_ENUM_LIMIT:
        return api_error(400, "too many constraints")
    return None


class T0ScriptTests(unittest.TestCase):
    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.tmp = Path(tmpdir.name)

    def run_cases(self, client, max_calls=40, cases=None):
        lines = []
        result = poc.run(
            client, cases or poc.build_cases(), max_calls, {FAKE_KEY}, self.tmp, report=lines.append)
        return result, "\n".join(lines)

    def adaptive(self, result):
        return result["records"][poc.BASELINE_CALLS + poc.MAX_WORLD_CALLS:]

    # --- the plan ---------------------------------------------------------------------

    def test_the_plan_is_38_calls_all_on_the_main_model(self):
        cases = poc.build_cases()

        self.assertEqual(len(cases), 38)
        self.assertLessEqual(len(cases), poc.HARD_CALL_LIMIT)
        self.assertEqual(poc.HARD_CALL_LIMIT, 40)
        self.assertEqual(poc.MAIN_MODEL, gemini_client.DEFAULT_MODEL)
        self.assertFalse(hasattr(poc, "COMPARE_MODEL"))
        self.assertEqual({case["model"] for case in cases}, {poc.MAIN_MODEL})
        self.assertEqual(
            [(group, sum(case["group"] == group for case in cases)) for group in ("baseline", "max_world_spec", "adaptive")],
            [("baseline", 24), ("max_world_spec", 6), ("adaptive", 8)],
        )
        self.assertEqual([case["group"] for case in cases[:24]], ["baseline"] * 24)
        self.assertEqual({case["concept"] for case in cases[:24]}, set(poc.CONCEPTS))

    def test_the_baseline_is_the_default_schema_for_the_default_world_with_the_budget_in_the_prompt(self):
        case = poc.build_cases()[0]

        self.assertNotIn("maxItems", json.dumps(case["schema"]))
        self.assertEqual(case["schema_demoted"], [])
        self.assertEqual(poc.world_of(case), WorldSpec.model_validate(poc.WORLD))
        self.assertIn(budget_text(DEFAULT_BUDGET), poc.contents_for(case))
        self.assertIn(case["concept"], poc.contents_for(case))

    def test_the_max_world_spec_is_at_every_limit_and_keeps_every_enum(self):
        world = poc.max_world_spec()
        cases = [case for case in poc.build_cases() if case["group"] == "max_world_spec"]

        self.assertEqual(
            (len(world.states), len(world.variables), len(world.actions), len(world.factions)), (50, 200, 100, 100))
        for case in cases:
            self.assertEqual(case["schema_demoted"], [])
            self.assertEqual(case["allowed"], {})
            self.assertEqual(case["enum_baseline"], 10_000)
            # 50 states + 200 variable keys + 100 factions + 100 actions and the two built-in ones.
            self.assertEqual(case["enum_count"], 452)
        self.assertEqual(len({case["concept"] for case in cases}), 6)

    def test_evaluation_uses_the_world_of_the_case(self):
        text = good_response(state="State40")  # only the max World Spec declares it
        default_case = poc.build_cases()[0]
        max_case = next(case for case in poc.build_cases() if case["group"] == "max_world_spec")

        self.assertEqual(poc.evaluate(text, default_case)["enum_violations"], ["State40"])
        self.assertEqual(poc.evaluate(text, max_case)["enum_violations"], [])
        self.assertEqual(poc.evaluate(text, max_case)["readiness_after"], "READY")
        self.assertNotEqual(poc.evaluate(text, default_case)["readiness_after"], "READY")

    # --- what is sent -----------------------------------------------------------------

    def test_no_sampling_parameter_is_sent_and_max_output_tokens_only_when_asked(self):
        client = FakeClient(good_response())

        result, _ = self.run_cases(client)

        for request in client.requests:
            config = request["config"]
            self.assertEqual((config.temperature, config.top_p, config.top_k), (None, None, None))
            self.assertEqual(request["model"], poc.MAIN_MODEL)
        self.assertTrue(all(request["config"].max_output_tokens is None for request in client.requests[:30]))
        self.assertEqual([record["max_output_tokens"] for record in result["records"][:30]], [None] * 30)

    def test_the_requested_and_the_serving_model_are_both_recorded(self):
        client = FakeClient(good_response(), api_error(500), good_response(), served="other-model-001")

        result, printed = self.run_cases(client, max_calls=3)

        self.assertEqual(
            [(record["requested_model"], record["model_version"]) for record in result["records"]],
            [(poc.MAIN_MODEL, "other-model-001"), (poc.MAIN_MODEL, None), (poc.MAIN_MODEL, "other-model-001")],
        )
        self.assertEqual(
            [(row["requested_model"], row["model_versions"]) for row in result["summary"]],
            [(poc.MAIN_MODEL, ["other-model-001"])],
        )
        saved = json.loads((self.tmp / "results.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["records"][0]["model_version"], "other-model-001")
        self.assertIn("other-model-001", printed)

    # --- the adaptive stage -----------------------------------------------------------

    def test_a_400_on_the_max_world_spec_leads_to_enum_demotion(self):
        client = FakeClient(good_response(), decide=server_with_enum_limit)

        result, _ = self.run_cases(client)
        adaptive = self.adaptive(result)
        max_world = result["records"][24:30]

        self.assertEqual((client.calls, result["stopped"]), (38, "completed"))
        self.assertEqual([record["status"] for record in max_world], [400] * 6)
        self.assertEqual({record["group"] for record in adaptive}, {"enum_demotion"})
        # Variables go first (452 -> 252, still over the limit), then factions (152, passes);
        # the other calls repeat the boundary: the passing level, then the failing one.
        self.assertEqual(
            [(record["role"], record["enum_count"], record["schema_demoted"]) for record in adaptive[:3]],
            [
                ("step", 252, ["variables"]),
                ("step", 152, ["variables", "factions"]),
                ("boundary_pass", 152, ["variables", "factions"]),
            ],
        )
        self.assertEqual(
            [record["status"] for record in adaptive], [400, 200, 200, 400, 200, 400, 200, 400])
        self.assertEqual(adaptive[3]["enum_count"], 252)
        # The demoted names are not enums any more, so the prompt has to list them.
        self.assertIn("Use only these variable keys", client.requests[30]["contents"])
        self.assertNotIn("Use only these factions", client.requests[30]["contents"])
        self.assertIn("Use only these factions", client.requests[31]["contents"])
        rows = {row["group"]: row for row in result["summary"]}
        self.assertEqual((rows["max_world_spec"]["http_400"], rows["max_world_spec"]["min_enum_count_rejected"]), (6, 452))
        self.assertEqual(
            (rows["enum_demotion"]["max_enum_count_accepted"], rows["enum_demotion"]["min_enum_count_rejected"]),
            (152, 252),
        )
        self.assertNotIn("max_output_tokens", rows)

    def test_one_400_on_the_max_world_spec_is_enough_for_enum_demotion(self):
        seen = []

        def reject_first_max_world(request):
            if is_max_world(request) and not seen:
                seen.append(request)
                return api_error(400)

        result, _ = self.run_cases(FakeClient(good_response(), decide=reject_first_max_world))

        self.assertEqual({record["group"] for record in self.adaptive(result)}, {"enum_demotion"})
        self.assertEqual(self.adaptive(result)[0]["role"], "step")
        self.assertEqual(self.adaptive(result)[0]["schema_demoted"], ["variables"])

    def test_demotion_stops_when_even_a_schema_without_enums_is_refused(self):
        def reject_all_max_world(request):
            return api_error(400) if is_max_world(request) else None

        client = FakeClient(good_response(), decide=reject_all_max_world)

        result, _ = self.run_cases(client)

        steps = self.adaptive(result)
        self.assertEqual((client.calls, result["stopped"]), (34, "completed"))
        self.assertEqual([record["enum_count"] for record in steps], [252, 152, 50, 0])
        self.assertEqual(
            [record["schema_demoted"] for record in steps][-1], ["variables", "factions", "actions", "states"])

    def test_no_400_on_the_max_world_spec_leads_to_the_max_output_tokens_check(self):
        client = FakeClient(
            good_response(), tokens={"prompt": 100, "candidates": 300, "thoughts": 300, "total": 700},
            finish_reason=types.FinishReason.STOP)

        result, _ = self.run_cases(client)
        adaptive = self.adaptive(result)

        self.assertEqual((client.calls, result["stopped"]), (38, "completed"))
        self.assertEqual({record["group"] for record in adaptive}, {"max_output_tokens"})
        self.assertEqual(
            [record["max_output_tokens"] for record in adaptive], [16384, 16384, 4096, 4096, 1536, 1536, 512, 512])
        self.assertEqual(
            [request["config"].max_output_tokens for request in client.requests[30:]],
            [16384, 16384, 4096, 4096, 1536, 1536, 512, 512],
        )
        # The tokens written, thinking included, are checked against the limit that was sent.
        self.assertEqual([record["within_max_output_tokens"] for record in adaptive], [True] * 6 + [False] * 2)
        row = next(row for row in result["summary"] if row["group"] == "max_output_tokens")
        self.assertEqual((row["over_max_output_tokens"], row["finish_reasons"]), (2, {"STOP": 8}))
        self.assertNotIn("enum_demotion", {row["group"] for row in result["summary"]})

    # --- recording and summary --------------------------------------------------------

    def test_a_response_is_scored_by_the_server_validator(self):
        record, _ = poc.call_once(FakeClient(good_response()), poc.build_cases()[0], set())

        self.assertTrue(record["parsed"] and record["model_valid"])
        self.assertEqual((record["readiness_before"], record["readiness_after"]), ("NEEDS_REVIEW", "READY"))
        self.assertEqual(record["auto_set_state"], 1)
        self.assertEqual(record["enum_violations"], [])
        self.assertEqual((record["enum_count"], record["schema_demoted"], record["max_output_tokens"]), (14, [], None))
        row = poc.summarize([record])[0]
        self.assertEqual((row["parsed"], row["ready_after"], row["avg_output_tokens"]), (1, 1, 10))

    def test_the_budget_overrun_is_recorded_and_counted_by_item(self):
        case = poc.build_cases()[0]
        within, _ = poc.call_once(FakeClient(good_response()), case, set())
        over, _ = poc.call_once(FakeClient(good_response(tags=[f"t{n}" for n in range(9)])), case, set())

        self.assertEqual((within["budget_overrun"], within["over_budget"]), ({}, False))
        self.assertEqual((over["budget_overrun"], over["over_budget"]), ({"tags": {"budget": 8, "found": 9}}, True))
        row = poc.summarize([within, over, {**over, "budget_overrun": {"nodes": {"budget": 12, "found": 13}}}])[0]
        self.assertEqual(row["budget_overrun_calls"], 2)
        self.assertEqual(
            row["budget_overrun_by_item"], {"nodes": 1, "options": 0, "conditions": 0, "effects": 0, "tags": 1})

    def test_the_cost_estimate_includes_thinking_and_tolerates_missing_tokens(self):
        def record(status, tokens, finish_reason=""):
            return {"group": "g", "requested_model": "m", "status": status, "latency_s": 1.0, "model_version": None,
                    "tokens": tokens, "finish_reason": finish_reason}

        full = record(200, {"prompt": 1000, "candidates": 2000, "thoughts": 3000, "total": 6000}, "STOP")
        no_thoughts = record(200, {"prompt": 3000, "candidates": 2000, "thoughts": None, "total": None}, "MAX_TOKENS")
        refused = {"group": "g", "requested_model": "m", "status": 400, "latency_s": 1.0, "model_version": None}

        self.assertAlmostEqual(poc.summarize([full])[0]["estimated_cost_usd"], 1000 * 0.30e-6 + 5000 * 2.50e-6)
        row = poc.summarize([full, no_thoughts, refused])[0]
        expected = ((1000 * 0.30e-6 + 5000 * 2.50e-6) + (3000 * 0.30e-6 + 2000 * 2.50e-6)) / 2
        self.assertAlmostEqual(row["estimated_cost_usd"], expected)
        self.assertEqual((row["avg_prompt_tokens"], row["avg_output_tokens"], row["avg_thought_tokens"]), (2000, 2000, 3000))
        self.assertEqual(row["finish_reasons"], {"STOP": 1, "MAX_TOKENS": 1})
        self.assertIsNone(poc.summarize([refused])[0]["estimated_cost_usd"])
        self.assertEqual(poc.summarize([refused])[0]["finish_reasons"], {})

    def test_the_finish_reason_of_each_answer_is_counted(self):
        client = FakeClient(good_response(), finish_reason=types.FinishReason.MAX_TOKENS)

        result, _ = self.run_cases(client, max_calls=3)

        self.assertEqual(result["summary"][0]["finish_reasons"], {"MAX_TOKENS": 3})
        self.assertEqual({record["finish_reason"] for record in result["records"]}, {"MAX_TOKENS"})

    # --- safety -----------------------------------------------------------------------

    def test_without_live_nothing_is_sent_and_no_key_is_read(self):
        output = io.StringIO()
        with patch.object(poc.genai, "Client", side_effect=AssertionError("no client")), patch.object(
            poc, "read_key", side_effect=AssertionError("no key")
        ), patch.object(poc, "call_once", side_effect=AssertionError("no call")), contextlib.redirect_stdout(output):
            code = poc.main(["--out", str(self.tmp)])

        text = output.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("nothing is sent", text)
        self.assertIn("38 calls", text)
        for line in ("24  baseline", "6  max_world_spec", "8  adaptive"):
            self.assertIn(line, text)
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_the_call_limit_is_hard(self):
        client = FakeClient(good_response())
        case = poc.build_cases()[0]

        result, _ = self.run_cases(client, max_calls=3)

        self.assertEqual((client.calls, result["stopped"]), (3, "call limit reached"))
        long_client = FakeClient(good_response())
        result, _ = self.run_cases(long_client, max_calls=500, cases=[case] * 45)
        self.assertEqual((long_client.calls, len(result["records"]), result["stopped"]), (40, 40, "call limit reached"))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            poc.main(["--max-calls", "500"])
        self.assertIn("limit 40", output.getvalue())

    def test_a_quota_error_stops_at_once(self):
        quota = errors.APIError(429, {"error": {"code": 429, "message": "quota", "status": "RESOURCE_EXHAUSTED"}})
        client = FakeClient(good_response(), quota, good_response())

        result, _ = self.run_cases(client)

        self.assertEqual(client.calls, 2)
        self.assertIn("429", result["stopped"])

    def test_a_rejected_key_stops_in_the_adaptive_stage_too(self):
        def reject_the_first_adaptive_call(request):
            if not is_max_world(request):
                return None
            return api_error(403) if "Use only these variable keys" in request["contents"] else api_error(400)

        client = FakeClient(good_response(), decide=reject_the_first_adaptive_call)

        result, _ = self.run_cases(client)

        self.assertEqual(client.calls, 31)
        self.assertIn("403", result["stopped"])
        self.assertEqual(result["records"][-1]["status"], 403)

    def test_a_rejected_key_stops_and_the_key_never_reaches_any_output(self):
        rejected = errors.APIError(403, {"error": {"code": 403, "message": f"bad key {FAKE_KEY}", "status": "X"}})
        client = FakeClient(good_response().replace("수집가", FAKE_KEY), rejected)

        result, printed = self.run_cases(client)

        written = "".join(path.read_text(encoding="utf-8") for path in self.tmp.rglob("*.json"))
        self.assertEqual(client.calls, 2)
        for text in (printed, written, json.dumps(result)):
            self.assertNotIn(FAKE_KEY, text)
        self.assertIn("[REDACTED]", written)

    def test_a_key_shaped_string_is_masked_even_when_it_is_not_the_key_in_use(self):
        other = "AIza" + "z" * 35
        client = FakeClient(api_error(500, f"echo {other}"))

        result, printed = self.run_cases(client, max_calls=1)

        written = (self.tmp / "results.json").read_text(encoding="utf-8")
        for text in (printed, written, json.dumps(result)):
            self.assertNotIn(other, text)
        self.assertNotIn(other, poc.mask(f"x {other}", set()))

    def test_the_key_is_read_from_one_line_of_the_env_file(self):
        env_file = self.tmp / ".env"
        env_file.write_text(f'# c\nOTHER=secret\nGEMINI_API_KEY="{FAKE_KEY}"\n', encoding="utf-8-sig")
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(poc.read_key(env_file), FAKE_KEY)
            self.assertNotIn("OTHER", os.environ)
            self.assertEqual(poc.read_key(self.tmp / "missing"), "")
            env_file.write_text("GEMINI_API_KEY=YOUR_GEMINI_API_KEY\n", encoding="utf-8")
            self.assertEqual(poc.read_key(env_file), "")


if __name__ == "__main__":
    unittest.main()
