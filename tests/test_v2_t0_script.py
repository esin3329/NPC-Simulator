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


class FakeClient:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0
        self.models = self

    def generate_content(self, **kwargs):
        self.calls += 1
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome
        usage = type("Usage", (), {f"{n}_token_count": 10 for n in ("prompt", "candidates", "thoughts", "total")})
        return type("Response", (), {"text": outcome, "usage_metadata": usage, "candidates": []})()


class T0ScriptTests(unittest.TestCase):
    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.tmp = Path(tmpdir.name)

    def run_cases(self, client, max_calls=40):
        lines = []
        result = poc.run(client, poc.build_cases(), max_calls, {FAKE_KEY}, self.tmp, report=lines.append)
        return result, "\n".join(lines)

    def test_the_plan_stays_within_the_call_budget_and_is_mostly_flash(self):
        cases = poc.build_cases()

        self.assertLessEqual(len(cases), 40)
        lite = [case for case in cases if case["model"] == poc.LITE_MODEL]
        self.assertTrue(0 < len(lite) <= 8)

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
