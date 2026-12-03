"""The v2 generation agent, with Gemini replaced by a script of answers. Nothing here calls the API."""

import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import gemini_client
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
from npcdoc.ids import is_windows_reserved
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


def tree(count: int) -> dict:
    """`count` nodes, depth 3: the root, four children, and the rest as leaves spread over them."""
    children = min(4, count - 1)
    nodes = [node("n0", [option(f"o{index}", f"n{index}") for index in range(1, children + 1)])]
    leaves = {index: [] for index in range(1, children + 1)}
    for index in range(children + 1, count):
        leaves[1 + (index - children - 1) % children].append(index)
    for index in range(1, children + 1):
        targets = leaves[index]
        nodes.append(
            node(f"n{index}", [option(f"o{target}", f"n{target}") for target in targets], is_end=not targets)
        )
    nodes.extend(node(f"n{index}", is_end=True) for index in range(children + 1, count))
    data = chain(2)
    return {**data, "nodes": nodes}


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
        self.assertEqual(config.max_output_tokens, generate.DEFAULT_MAX_OUTPUT_TOKENS)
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
        script = Script(tree(DEFAULT_MAX_NODES + 3))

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
        self.assertIn(result.validation["production_readiness"], ("NEEDS_REVIEW", "READY"))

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

        self.assertEqual(
            [config.max_output_tokens for config in script.configs], [4000, 6000, generate.DEFAULT_MAX_OUTPUT_TOKENS]
        )
        self.assertEqual(result.metrics["max_output_tokens"], 6000)

    def test_settings_ignore_invalid_values_and_have_floors(self):
        with patch.dict(os.environ, {"V2_GENERATE_MAX_OUTPUT_TOKENS": "lots", "V2_SCHEMA_ENUM_BASELINE": "many"}):
            with self.assertLogs("npc_simulator", "WARNING"):
                self.assertEqual(get_max_output_tokens(), generate.DEFAULT_MAX_OUTPUT_TOKENS)
                self.assertEqual(get_enum_baseline(), generate.DEFAULT_ENUM_BASELINE)
        with patch.dict(os.environ, {"V2_GENERATE_MAX_OUTPUT_TOKENS": "10", "V2_SCHEMA_ENUM_BASELINE": "-4"}):
            self.assertEqual(get_max_output_tokens(), generate.MIN_OUTPUT_TOKENS)
            self.assertEqual(get_enum_baseline(), 0)
        with patch.dict(os.environ, {"V2_SCHEMA_ENUM_BASELINE": "0"}):
            script = Script(chain(3))
            self.assertEqual(run(script).metrics["schema_demoted"], ["variables", "factions", "actions", "states"])


class RetryOnCriticalTests(unittest.TestCase):
    def assert_retried(self, bad, *expected, good=None, **options):
        good = chain(3) if good is None else good
        script = Script(bad, good)
        result = run(script, **options)

        self.assertEqual(len(script.prompts), 2)
        for text in expected:
            self.assertIn(text, script.prompts[1])
        self.assertEqual(result.metrics["retries"], 1)
        self.assertEqual(result.metrics["model_calls"], 2)
        report = validate_npc(result.document, world(), max_depth=options.get("max_dialogue_depth", 3))
        self.assertEqual(report["production_readiness"], "READY")
        return result

    def test_an_undeclared_variable_in_a_condition_is_retried(self):
        bad = chain(3)
        bad["nodes"][0]["options"][0]["conditions"] = [{"var": "player.nope", "op": "==", "value": "1"}]
        self.assert_retried(bad, "player.nope")

    def test_an_effect_without_a_required_field_is_retried(self):
        bad = chain(3)
        bad["nodes"][0]["options"][0]["effects"] = [{"action": "set_variable", "key": "player.reputation"}]
        self.assert_retried(bad, "value")

    def test_an_undeclared_action_is_retried(self):
        bad = chain(3)
        bad["nodes"][0]["options"][0]["effects"] = [{"action": "teleport"}]
        self.assert_retried(bad, "teleport")

    def test_an_unknown_faction_is_retried(self):
        bad = chain(3, faction="pirates")
        self.assert_retried(bad, "pirates")

    def test_a_broken_link_is_retried(self):
        bad = chain(3)
        bad["nodes"][1]["options"][0]["next_node_id"] = "missing"
        self.assert_retried(bad, "broken_link")

    def test_a_cycle_is_retried(self):
        bad = chain(3)
        bad["nodes"][1]["options"].append(option("back", "n0"))
        self.assert_retried(bad, "cycle")

    def test_a_path_deeper_than_the_limit_is_retried_unless_the_limit_is_raised(self):
        self.assert_retried(chain(4), "depth_exceeded")

        script = Script(chain(4))
        result = run(script, max_dialogue_depth=4)
        self.assertEqual(len(script.prompts), 1)
        self.assertEqual(result.metrics["retries"], 0)

    def test_an_unreachable_node_is_retried(self):
        bad = chain(3)
        bad["nodes"].append(node("island", is_end=True))
        self.assert_retried(bad, "unreachable")

    def test_retries_exhausted_by_critical_issues_fail_the_generation(self):
        bad = chain(3)
        bad["nodes"][1]["options"][0]["next_node_id"] = "missing"
        script = Script(bad, bad, bad)

        with self.assertRaises(GenerationFailed) as caught:
            run(script)

        self.assertEqual(len(script.prompts), 3)
        self.assertEqual(caught.exception.model_calls, 3)
        self.assertIn("broken_link", caught.exception.last_error)


class ReviewOnlyTests(unittest.TestCase):
    def check_accepted(self, bad):
        script = Script(bad)
        result = run(script)

        self.assertEqual(len(script.prompts), 1)
        self.assertEqual(result.metrics["retries"], 0)
        self.assertEqual(result.validation["production_readiness"], "NEEDS_REVIEW")
        self.assertIn("issue_details", result.validation)
        return result

    def test_a_dead_end_that_is_not_marked_as_an_end_is_accepted_for_review(self):
        bad = chain(3)
        bad["nodes"][2]["is_end"] = False
        result = self.check_accepted(bad)
        self.assertIn("dead_end", [item["code"] for item in result.validation["issue_details"]])

    def test_a_very_long_line_is_accepted_for_review(self):
        bad = chain(3)
        bad["nodes"][0]["text"] = "가" * 400
        self.check_accepted(bad)

    def test_auto_set_state_is_reported_as_an_info_note(self):
        data = chain(3)
        data["nodes"][1]["state_context"] = "Guarded"
        result = run(Script(data))

        self.assertGreaterEqual(result.metrics["auto_set_state"], 1)
        self.assertIn("auto_set_state", [item["code"] for item in result.validation["info_details"]])


def fake_gemini(*responses):
    """A genai.Client replacement that answers each generate_content call with the next response."""
    queue = list(responses)

    class FakeModels:
        def generate_content(self, **kwargs):
            return queue.pop(0)

    class FakeClient:
        def __init__(self, **kwargs):
            self.models = FakeModels()

    return FakeClient


def response(text, prompt=100, output=40, thoughts=7, version="m-1"):
    usage = SimpleNamespace(prompt_token_count=prompt, candidates_token_count=output, thoughts_token_count=thoughts)
    return SimpleNamespace(text=text, usage_metadata=usage, model_version=version)


def call_text():
    return gemini_client.generate_text("hi", None)


class UsageTests(unittest.TestCase):
    def test_each_successful_call_is_recorded_and_the_text_is_still_returned(self):
        with patch.object(gemini_client.genai, "Client", fake_gemini(response("a"), response("b"))):
            with gemini_client.collect_usage() as records:
                self.assertEqual(call_text(), "a")
                self.assertEqual(call_text(), "b")

        expected = {
            "prompt_token_count": 100,
            "candidates_token_count": 40,
            "thoughts_token_count": 7,
            "model_version": "m-1",
        }
        self.assertEqual(records, [expected, expected])

    def test_a_response_without_usage_gives_none_values(self):
        bare = SimpleNamespace(text="x", usage_metadata=None, model_version=None)
        odd = SimpleNamespace(
            text="y",
            usage_metadata=SimpleNamespace(
                prompt_token_count=MagicMock(), candidates_token_count="5", thoughts_token_count=True
            ),
            model_version=MagicMock(),
        )
        with patch.object(gemini_client.genai, "Client", fake_gemini(bare, odd)):
            with gemini_client.collect_usage() as records:
                self.assertEqual(call_text(), "x")
                self.assertEqual(call_text(), "y")

        none = {
            "prompt_token_count": None,
            "candidates_token_count": None,
            "thoughts_token_count": None,
            "model_version": None,
        }
        self.assertEqual(records, [none, none])

    def test_nothing_is_recorded_outside_the_block_and_nested_blocks_both_see_calls(self):
        responses = (response("1"), response("2"), response("3"), response("4"))
        with patch.object(gemini_client.genai, "Client", fake_gemini(*responses)):
            with gemini_client.collect_usage() as outer:
                call_text()
                with gemini_client.collect_usage() as inner:
                    call_text()
                call_text()
            call_text()

        self.assertEqual(len(outer), 3)
        self.assertEqual(len(inner), 1)

    def test_generate_npc_sums_the_tokens_over_the_attempts(self):
        good = json.dumps(chain(3))
        client = fake_gemini(response("{not json", 100, 40, 7), response(good, 30, 20, 3))
        with patch.object(gemini_client.genai, "Client", client):
            result = generate_npc(world(), "기록 보관소 관리인")

        self.assertEqual(result.metrics["model_calls"], 2)
        self.assertEqual(result.metrics["input_tokens"], 130)
        self.assertEqual(result.metrics["output_tokens"], 60)
        self.assertEqual(result.metrics["thought_tokens"], 10)
        self.assertIsInstance(result.metrics["latency_ms"], int)
        self.assertGreaterEqual(result.metrics["latency_ms"], 0)

    def test_without_usage_the_token_totals_are_zero_and_latency_is_an_int(self):
        metrics = run(Script(chain(3))).metrics

        self.assertEqual((metrics["input_tokens"], metrics["output_tokens"], metrics["thought_tokens"]), (0, 0, 0))
        self.assertIsInstance(metrics["latency_ms"], int)


class AutoIdTests(unittest.TestCase):
    def parse(self, system_name, npc_id=None, **kwargs):
        data = chain(3, system_name=system_name)
        return generate.parse_document(json.dumps(data), npc_id, **kwargs)

    def test_a_windows_reserved_system_name_gets_a_suffix(self):
        self.assertEqual(self.parse("con").npc_id, "con_npc")
        self.assertEqual(self.parse("NUL").npc_id, "NUL_npc")
        self.assertEqual(self.parse("com1").npc_id, "com1_npc")
        self.assertEqual(self.parse("Conan").npc_id, "Conan")

    def test_an_explicit_npc_id_is_not_rewritten(self):
        self.assertEqual(self.parse("con", npc_id="con").npc_id, "con")

    def test_a_long_system_name_is_shortened_and_not_reserved(self):
        npc_id = self.parse("a" * 100).npc_id
        self.assertLessEqual(len(npc_id), 64)
        self.assertFalse(is_windows_reserved(npc_id))

    def test_the_world_spec_decides_whether_undeclared_names_are_refused(self):
        data = chain(3)
        data["nodes"][0]["options"][0]["conditions"] = [{"var": "player.nope", "op": "==", "value": "1"}]
        text = json.dumps(data)

        with self.assertRaises(ValueError):
            generate.parse_document(text, world_spec=world())
        self.assertIsInstance(generate.parse_document(text), NpcDocument)


if __name__ == "__main__":
    unittest.main()
