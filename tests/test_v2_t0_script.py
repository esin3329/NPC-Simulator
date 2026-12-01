"""The T0 script's safety rules, checked without any network call."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from google.genai import errors

import gemini_client
from scripts import poc_gemini_schema as poc
from tests.v2_fixtures import node


FAKE_KEY = "AIza" + "k" * 35


def good_response() -> str:
    return json.dumps(
        {
            "profile": {"system_name": "keeper", "display_name": "수집가", "personality_tags": [], "faction": "wardens"},
            "root_node": "root",
            "nodes": [
                node("root", [{"id": "a", "text": "묻는다", "next_node_id": "end", "effects": []}]),
                node("end", state="Trusting", is_end=True),
            ],
        },
        ensure_ascii=False,
    )


def api_error(code: int, message: str = "refused") -> errors.APIError:
    return errors.APIError(code, {"error": {"code": code, "message": message, "status": "X"}})


class FakeClient:
    """Answers with the given outcomes in turn, repeating the last one. A model listed in
    `failing` always raises that error; `served` is the model_version of every answer."""

    def __init__(self, *outcomes, served="served-version", failing=None):
        self.outcomes = list(outcomes)
        self.served = served
        self.failing = failing or {}
        self.calls = 0
        self.requests = []
        self.models = self

    def generate_content(self, **kwargs):
        self.calls += 1
        self.requests.append(kwargs)
        if kwargs["model"] in self.failing:
            raise self.failing[kwargs["model"]]
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome
        usage = type("Usage", (), {f"{n}_token_count": 10 for n in ("prompt", "candidates", "thoughts", "total")})
        fields = {"text": outcome, "usage_metadata": usage, "candidates": [], "model_version": self.served}
        return type("Response", (), fields)()


class T0ScriptTests(unittest.TestCase):
    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.tmp = Path(tmpdir.name)

    def run_cases(self, client, max_calls=40):
        lines = []
        result = poc.run(client, poc.build_cases(), max_calls, {FAKE_KEY}, self.tmp, report=lines.append)
        return result, "\n".join(lines)

    def test_the_plan_stays_within_the_call_budget_and_is_mostly_the_app_default(self):
        cases = poc.build_cases()

        self.assertLessEqual(len(cases), 40)
        self.assertEqual(poc.MAIN_MODEL, gemini_client.DEFAULT_MODEL)
        compare = [case for case in cases if case["model"] == poc.COMPARE_MODEL]
        self.assertTrue(0 < len(compare) <= 8)
        # The comparison calls come last, so whatever happens to them, the main ones are done.
        self.assertEqual(cases[-len(compare):], compare)
        self.assertEqual({case["model"] for case in cases[:-len(compare)]}, {poc.MAIN_MODEL})

    def test_no_sampling_parameter_is_sent(self):
        client = FakeClient(good_response())

        self.run_cases(client)

        for request in client.requests:
            config = request["config"]
            self.assertEqual((config.temperature, config.top_p, config.top_k), (None, None, None))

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

    def test_an_unavailable_comparison_model_does_not_stop_the_run(self):
        client = FakeClient(good_response(), failing={poc.COMPARE_MODEL: api_error(404)})

        result, _ = self.run_cases(client)

        self.assertEqual((client.calls, result["stopped"]), (len(poc.build_cases()), "completed"))
        for record in result["records"]:
            expected = 404 if record["requested_model"] == poc.COMPARE_MODEL else 200
            self.assertEqual(record["status"], expected)

    def test_a_stop_on_the_comparison_model_keeps_every_main_result(self):
        client = FakeClient(good_response(), failing={poc.COMPARE_MODEL: api_error(403)})
        main_calls = sum(case["model"] == poc.MAIN_MODEL for case in poc.build_cases())

        result, _ = self.run_cases(client)

        # 403 still stops at once, after all the main calls.
        self.assertEqual(client.calls, main_calls + 1)
        self.assertIn("403", result["stopped"])
        self.assertEqual([record["status"] for record in result["records"]], [200] * main_calls + [403])

    def test_without_live_nothing_is_sent_and_no_key_is_read(self):
        output = io.StringIO()
        with patch.object(poc.genai, "Client", side_effect=AssertionError("no client")), patch.object(
            poc, "read_key", side_effect=AssertionError("no key")
        ), contextlib.redirect_stdout(output):
            code = poc.main(["--out", str(self.tmp)])

        self.assertEqual(code, 0)
        self.assertIn("nothing is sent", output.getvalue())

    def test_the_call_limit_is_hard(self):
        client = FakeClient(good_response())

        result, _ = self.run_cases(client, max_calls=3)

        self.assertEqual((client.calls, result["stopped"]), (3, "call limit reached"))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            poc.main(["--max-calls", "500"])
        self.assertIn("limit 40", output.getvalue())

    def test_a_quota_error_stops_at_once(self):
        quota = errors.APIError(429, {"error": {"code": 429, "message": "quota", "status": "RESOURCE_EXHAUSTED"}})
        client = FakeClient(good_response(), quota, good_response())

        result, _ = self.run_cases(client)

        self.assertEqual(client.calls, 2)
        self.assertIn("429", result["stopped"])

    def test_a_rejected_key_stops_and_the_key_never_reaches_any_output(self):
        rejected = errors.APIError(403, {"error": {"code": 403, "message": f"bad key {FAKE_KEY}", "status": "X"}})
        client = FakeClient(good_response().replace("수집가", FAKE_KEY), rejected)

        result, printed = self.run_cases(client)

        written = "".join(path.read_text(encoding="utf-8") for path in self.tmp.rglob("*.json"))
        self.assertEqual(client.calls, 2)
        for text in (printed, written, json.dumps(result)):
            self.assertNotIn(FAKE_KEY, text)
        self.assertIn("[REDACTED]", written)

    def test_a_response_is_scored_by_the_server_validator(self):
        record, _ = poc.call_once(FakeClient(good_response()), poc.build_cases()[0], set())

        self.assertTrue(record["parsed"] and record["model_valid"])
        self.assertEqual((record["readiness_before"], record["readiness_after"]), ("NEEDS_REVIEW", "READY"))
        self.assertEqual(record["auto_set_state"], 1)
        self.assertEqual(record["enum_violations"], [])
        row = poc.summarize([record])[0]
        self.assertEqual((row["parsed"], row["ready_after"], row["avg_output_tokens"]), (1, 1, 10))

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
