"""The v2 generation agent, with Gemini replaced by a script of answers. Nothing here calls the API."""

import json
import os
import unittest
from unittest.mock import patch

from google.genai import errors

from agents import generate
from agents.generate import GenerationFailed, budget_overrun, generate_npc, get_enum_baseline, get_max_output_tokens
from npcdoc.gemini_schema import (
    DEFAULT_MAX_CONDITIONS,
    DEFAULT_MAX_EFFECTS,
    DEFAULT_MAX_NODES,
    DEFAULT_MAX_OPTIONS,
    DEFAULT_MAX_TAGS,
    GenerationBudget,
)
from npcdoc.models import NpcDocument, WorldSpec
from orchestrator import QUOTA_EXCEEDED_MESSAGE, public_error_message
from tests.v2_fixtures import node, option, world_spec_data
from validation import validate_npc


def world(**changes) -> WorldSpec:
    return WorldSpec.model_validate({**world_spec_data(), **changes})


def chain(count: int, **profile) -> dict:
    """What the model writes: `count` nodes in a row, the last one an end. Ids are the model's."""
    nodes = [
        node(f"n{index}", [option(f"o{index}", f"n{index + 1}")] if index < count - 1 else [], is_end=index == count - 1)
        for index in range(count)
    ]
    return {
        "profile": {
            "system_name": "archive_keeper",
            "display_name": "기록 관리인",
            "personality_tags": ["신중함"],
            "faction": "authority",
            **profile,
        },
        "root_node": "n0",
        "nodes": nodes,
    }


class Script:
    """Stands in for generate_text: returns the next answer, and keeps what it was asked."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.prompts = []
        self.configs = []

    def __call__(self, contents, config, api_key=None):
        self.prompts.append(contents)
        self.configs.append(config)
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)


def run(script, concept="기록 보관소 관리인", **options):
    with patch.object(generate, "generate_text", script):
        return generate_npc(world(), concept, **options)


class GenerateTests(unittest.TestCase):
    def test_a_valid_answer_becomes_a_document_with_the_server_fields_after_one_call(self):
        script = Script(chain(3))

        result = run(script)

        self.assertEqual(len(script.prompts), 1)
        self.assertIsInstance(result.document, NpcDocument)
        self.assertEqual(result.document.npc_id, "archive_keeper")
        self.assertEqual(result.document.schema_version, "2.0")
        self.assertTrue(all(item.loc_key for item in result.document.nodes))
        self.assertEqual(result.metrics["model_calls"], 1)
        self.assertEqual(result.metrics["retries"], 0)
        self.assertEqual(result.metrics["budget_overrun"], {})
        self.assertEqual(result.metrics["schema_demoted"], [])
        self.assertEqual(result.notes, [])
        self.assertEqual(run(Script(chain(3)), npc_id="guard_x").document.npc_id, "guard_x")

    def test_the_request_asks_for_json_in_the_schema_without_max_items_or_sampling_settings(self):
        script = Script(chain(3))
        run(script)

        config = script.configs[0]
        self.assertEqual(config.response_mime_type, "application/json")
        self.assertNotIn("maxItems", json.dumps(config.response_schema))
        self.assertEqual(config.response_schema["properties"]["nodes"]["minItems"], 1)
        self.assertIsNone(config.max_output_tokens)
        self.assertIsNone(config.temperature)

    def test_the_prompt_states_the_budget_from_the_schema_module_constants(self):
        script = Script(chain(3))
        run(script)

        prompt = script.prompts[0]
        for expected in (
            f"at most {DEFAULT_MAX_NODES} nodes in all",
            f"at most {DEFAULT_MAX_OPTIONS} options per node",
            f"at most {DEFAULT_MAX_CONDITIONS} conditions",
            f"at most {DEFAULT_MAX_EFFECTS} effects per option",
            f"at most {DEFAULT_MAX_TAGS} personality tags",
        ):
            self.assertIn(expected, prompt)
        self.assertIn("at most 3 nodes on any path", prompt)

        script = Script(chain(2))
        run(script, budget=GenerationBudget(nodes=5, options=2, conditions=1, effects=2, tags=3), max_dialogue_depth=2)
        self.assertIn("at most 5 nodes in all, at most 2 options per node", script.prompts[0])
        self.assertIn("at most 3 personality tags", script.prompts[0])
        self.assertIn("at most 2 nodes on any path", script.prompts[0])

    def test_demoted_enums_are_listed_in_the_prompt_and_recorded(self):
        script = Script(chain(3))
        result = run(script, enum_baseline=10)  # the fixture has 13 names: the variable keys go

        self.assertEqual(result.metrics["schema_demoted"], ["variables"])
        self.assertIn(
            'Use only these variable keys (conditions and set_variable): ["player.reputation", "quest.incinerator_key", "player.title"]',
            script.prompts[0],
        )
        condition = script.configs[0].response_schema["properties"]["nodes"]["items"]["properties"]["options"]["items"]
        self.assertEqual(condition["properties"]["conditions"]["items"]["properties"]["var"], {"type": "STRING"})

        script = Script(chain(3))
        run(script)
        self.assertNotIn("Use only these", script.prompts[0])

    def test_a_document_over_budget_but_inside_the_limits_is_kept_without_a_retry(self):
        script = Script(chain(DEFAULT_MAX_NODES + 3))

        result = run(script)

        self.assertEqual(len(script.prompts), 1)
        self.assertEqual(len(result.document.nodes), DEFAULT_MAX_NODES + 3)
        self.assertEqual(result.metrics["budget_overrun"], {"nodes": {"budget": DEFAULT_MAX_NODES, "found": DEFAULT_MAX_NODES + 3}})
        findings = [item for item in result.notes if item.code == "generation_budget_exceeded"]
        self.assertEqual([item.severity for item in findings], ["info"])
        self.assertIn(f"nodes {DEFAULT_MAX_NODES + 3} (budget {DEFAULT_MAX_NODES})", findings[0].message)

        report = validate_npc(result.document, world(), notes=result.notes)
        self.assertIn("generation_budget_exceeded", [item["code"] for item in report["info_details"]])
        self.assertNotEqual(report["production_readiness"], "FAILED")

    def test_the_budget_check_counts_the_largest_node_and_option(self):
        data = chain(2)
        data["profile"]["personality_tags"] = [f"t{index}" for index in range(DEFAULT_MAX_TAGS + 1)]
        data["nodes"][0]["options"] = [option(f"o{index}", "n1") for index in range(DEFAULT_MAX_OPTIONS + 2)]
        data["nodes"][0]["options"][0]["effects"] = [
            {"action": "set_state", "state": "Idle"} for _ in range(DEFAULT_MAX_EFFECTS + 1)
        ]
        data["nodes"][0]["options"][1]["conditions"] = [
            {"var": "player.reputation", "op": ">", "value": "1"} for _ in range(DEFAULT_MAX_CONDITIONS + 1)
        ]
        document = generate.parse_document(json.dumps(data), "x")

        self.assertEqual(
            budget_overrun(document, GenerationBudget()),
            {
                "options": {"budget": DEFAULT_MAX_OPTIONS, "found": DEFAULT_MAX_OPTIONS + 2},
                "conditions": {"budget": DEFAULT_MAX_CONDITIONS, "found": DEFAULT_MAX_CONDITIONS + 1},
                "effects": {"budget": DEFAULT_MAX_EFFECTS, "found": DEFAULT_MAX_EFFECTS + 1},
                "tags": {"budget": DEFAULT_MAX_TAGS, "found": DEFAULT_MAX_TAGS + 1},
            },
        )
        self.assertEqual(budget_overrun(document, GenerationBudget(nodes=1, options=10, conditions=10, effects=10, tags=10)),
                         {"nodes": {"budget": 1, "found": 2}})

    def test_a_document_over_the_document_limit_is_sent_back_with_the_error(self):
        too_big = chain(501)  # NpcDocument allows 500 nodes
        script = Script(too_big, chain(3))

        result = run(script)

        self.assertEqual(len(script.prompts), 2)
        self.assertNotIn("previous answer", script.prompts[0])
        self.assertIn("previous answer was rejected", script.prompts[1])
        self.assertIn("nodes", script.prompts[1])
        self.assertEqual((result.metrics["model_calls"], result.metrics["retries"]), (2, 1))
        self.assertEqual(result.metrics["budget_overrun"], {})

    def test_invalid_json_and_a_broken_shape_are_retried_up_to_two_times_and_then_fail(self):
        script = Script("{not json", {"profile": {}, "nodes": []}, [1, 2])

        with self.assertRaises(GenerationFailed) as raised:
            run(script)

        self.assertEqual(len(script.prompts), 3)
        self.assertEqual(raised.exception.model_calls, 3)
        self.assertIn("one JSON object", raised.exception.last_error)
        self.assertIn("rejected", script.prompts[2])
        self.assertNotIn("one JSON object", script.prompts[2])  # it holds the error from the call before

        script = Script("{not json", chain(3))
        self.assertEqual(run(script, max_retries=1).metrics["retries"], 1)
        script = Script("{not json")
        with self.assertRaises(GenerationFailed):
            run(script, max_retries=0)
        self.assertEqual(len(script.prompts), 1)

    def test_a_quota_error_is_not_retried_here_and_keeps_its_public_message(self):
        quota = errors.APIError(429, {"error": {"code": 429, "message": "quota", "status": "RESOURCE_EXHAUSTED"}})
        script = Script(quota, chain(3))

        with self.assertRaises(errors.APIError) as raised:
            run(script)

        self.assertIs(raised.exception, quota)
        self.assertEqual(len(script.prompts), 1)
        self.assertEqual(public_error_message(raised.exception), QUOTA_EXCEEDED_MESSAGE)

    def test_state_transitions_are_repaired_and_counted(self):
        data = chain(2)
        data["nodes"][1]["state_context"] = "Trusting"  # n0 (Idle) -> n1 (Trusting) with no set_state

        result = run(Script(data))

        self.assertEqual(result.metrics["auto_set_state"], 1)
        self.assertEqual([item.code for item in result.notes], ["auto_set_state"])
        self.assertEqual(result.document.nodes[0].options[0].effects[-1].state, "Trusting")

    def test_max_output_tokens_comes_from_the_argument_or_the_setting(self):
        script = Script(chain(3), chain(3), chain(3))
        run(script, max_output_tokens=4000)
        with patch.dict(os.environ, {"V2_GENERATE_MAX_OUTPUT_TOKENS": "6000"}):
            result = run(script)
            self.assertEqual(get_max_output_tokens(), 6000)
        run(script)

        self.assertEqual([config.max_output_tokens for config in script.configs], [4000, 6000, None])
        self.assertEqual(result.metrics["max_output_tokens"], 6000)

    def test_settings_ignore_invalid_values_and_have_floors(self):
        with patch.dict(os.environ, {"V2_GENERATE_MAX_OUTPUT_TOKENS": "lots", "V2_SCHEMA_ENUM_BASELINE": "many"}):
            with self.assertLogs("npc_simulator", "WARNING"):
                self.assertIsNone(get_max_output_tokens())
                self.assertEqual(get_enum_baseline(), generate.DEFAULT_ENUM_BASELINE)
        with patch.dict(os.environ, {"V2_GENERATE_MAX_OUTPUT_TOKENS": "10", "V2_SCHEMA_ENUM_BASELINE": "-4"}):
            self.assertEqual(get_max_output_tokens(), generate.MIN_OUTPUT_TOKENS)
            self.assertEqual(get_enum_baseline(), 0)
        with patch.dict(os.environ, {"V2_SCHEMA_ENUM_BASELINE": "0"}):
            script = Script(chain(3))
            self.assertEqual(run(script).metrics["schema_demoted"], ["variables", "factions", "actions", "states"])


if __name__ == "__main__":
    unittest.main()
