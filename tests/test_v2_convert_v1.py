import json
import random
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import orchestrator as orchestrator_module
from npcdoc import convert_v1 as convert_v1_module
from npcdoc.convert_v1 import ConversionError, convert_v1, convert_v1_file
from npcdoc.models import END_NODE_TEXT, Condition, NpcDocument, WorldSpec
from orchestrator import Orchestrator
from schemas import GenerateNpcRequest
from storage.documents import CorruptDocumentError, DocumentStore
from tests.test_product_regression import SAMPLE_BLUEPRINT, VALID_CODE
from validation import validate_npc


def sample() -> dict:
    return json.loads(json.dumps(SAMPLE_BLUEPRINT))


def v1_node(state: str, options=(), text: str = "대사") -> dict:
    return {"speaker": "npc", "state_context": state, "dialogue_text": text, "options": list(options)}


def v1_option(target: str, conditions=None, text: str = "선택") -> dict:
    return {"option_text": text, "next_node_id": target, "required_conditions": conditions or {}}


def with_condition(conditions) -> dict:
    blueprint = sample()
    blueprint["dialogue_system"]["nodes"]["root"]["options"][0]["required_conditions"] = conditions
    return blueprint


def converted_conditions(result) -> list[tuple]:
    return [(item.var, item.op, item.value) for item in result.document.nodes[0].options[0].conditions]


def codes(result) -> list[str]:
    return [item["code"] for item in result.report["issue_details"]]


# The example in "Build with Gemini XPRIZE.md", which shows how v1 wrote conditions and relied
# on node states without set_state. Copied here because that file may not be published.
DOCUMENTED_EXAMPLE = {
    "npc_profile": {
        "system_name": "cain_vampire_incinerator",
        "display_name": "카인 (소각장 관리인)",
        "personality_tags": ["Tsundere", "Vampire", "Childish", "Gruff"],
        "faction": "Scrap_Union",
        "base_states": ["IDLE", "INCINERATING", "REWARDING"],
    },
    "dialogue_system": {
        "root_node": "node_init_001",
        "nodes": {
            "node_init_001": v1_node(
                "IDLE",
                [
                    v1_option("node_work_002"),
                    v1_option("node_potion_003", {"friendship_stat": {"operator": ">=", "value": 50}}),
                ],
            ),
            "node_work_002": v1_node("INCINERATING"),
            "node_potion_003": v1_node("REWARDING"),
        },
    },
    "runtime_simulation_sandbox": {
        "validation_status": "PASSED",
        "agent_conversations": [{"turn": 1, "player_action": "인사", "npc_response": "뭐야?"}],
    },
}


class FixtureConversionTests(unittest.TestCase):
    def test_sample_blueprint_converts_to_a_ready_document(self):
        result = convert_v1(sample())

        self.assertEqual(result.report["issues"], [])
        self.assertEqual(result.report["production_readiness"], "READY")
        self.assertEqual(result.document.npc_id, "archive_memory_keeper")
        self.assertEqual([node.id for node in result.document.nodes], ["root", "trust"])
        root = result.document.nodes[0]
        self.assertEqual((root.loc_key, root.options[0].id), ("npc.archive_memory_keeper.root", "opt_1"))
        self.assertEqual(root.options[0].loc_key, "npc.archive_memory_keeper.root.opt_1")
        self.assertEqual([(effect.action, effect.state) for effect in root.options[0].effects],
                         [("set_state", "Trusting")])
        self.assertTrue(result.document.nodes[1].is_end)
        self.assertEqual(result.world_spec.states, ["Idle", "Trusting"])
        self.assertEqual(result.world_spec.factions, ["Archive Wardens"])
        json.dumps(result.report)

    def test_report_says_the_sandbox_was_dropped_and_counts_added_transitions(self):
        report = convert_v1(sample()).report

        self.assertIn("conversion: dropped: runtime_simulation_sandbox", report["info"])
        self.assertEqual(report["conversion"]["dropped"], ["runtime_simulation_sandbox"])
        self.assertEqual(report["conversion"]["auto_set_state"], 1)
        self.assertEqual(report["conversion"]["unfixed_state_mismatches"], [])
        self.assertFalse(report["conversion"]["lost_game_logic"])
        self.assertNotIn("state_mismatch", [item["code"] for item in report["issue_details"]])

    def test_documented_example_keeps_its_condition_and_implicit_states(self):
        result = convert_v1(DOCUMENTED_EXAMPLE)

        self.assertEqual(result.report["production_readiness"], "READY", result.report["issues"])
        locked = result.document.nodes[0].options[1]
        self.assertEqual([(item.var, item.op, item.value) for item in locked.conditions],
                         [("friendship_stat", ">=", "50")])
        self.assertEqual(result.world_spec.variable_index()["friendship_stat"].type, "int")
        self.assertEqual(result.report["conversion"]["auto_set_state"], 2)
        self.assertEqual(codes(result), [])
        unlocked = validate_npc(
            result.document, result.world_spec,
            scenarios=[{"name": "friend", "variables": {"friendship_stat": "50"}}],
        )["simulation"][1]
        self.assertEqual(unlocked["unvisited_nodes"], [])

    def test_a_bundle_saved_by_the_real_v1_pipeline_converts(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            v1 = Orchestrator(output_dir=Path(tmpdir))
            v1.persist_generations = True
            with patch.object(
                orchestrator_module, "run_design_agent", return_value=json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False)
            ), patch.object(orchestrator_module, "run_developer_agent", return_value=VALID_CODE), patch.object(
                orchestrator_module, "run_bulk_generator", return_value=["기록은 젖어 있습니다.", {"dialogue": "쉿."}]
            ):
                generation = v1.execute_pipeline(
                    GenerateNpcRequest(user_prompt="비공개 컨셉", max_dialogue_depth=2), owner_id="owner-secret"
                )
            path = Path(tmpdir) / f"{generation['generation_id']}.json"
            result = convert_v1_file(path)

        self.assertEqual(result.report["production_readiness"], "READY", result.report["issues"])
        self.assertEqual([line.text for line in result.document.ambient_lines], ["기록은 젖어 있습니다.", "쉿."])
        self.assertEqual(result.document.ambient_lines[0].loc_key, "bark.archive_memory_keeper.amb_1")
        self.assertEqual(result.report["conversion"]["source"], "bundle")
        self.assertEqual(result.report["conversion"]["dropped"], ["runtime_simulation_sandbox", "code"])
        everything = result.document.model_dump_json() + json.dumps(result.report, ensure_ascii=False)
        for private in ("owner-secret", "비공개 컨셉", "MonoBehaviour"):
            self.assertNotIn(private, everything)

    def test_json_text_bytes_and_files_are_accepted(self):
        expected = convert_v1(sample()).document
        bundle = json.dumps({"blueprint": json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False)}, ensure_ascii=False)
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "bundle.json"
            path.write_text(bundle, encoding="utf-8-sig")  # a file saved by a Windows editor
            from_file = convert_v1_file(path).document

        for source in (bundle, bundle.encode("utf-8"), {"blueprint": sample()}):
            self.assertEqual(convert_v1(source).document, expected)
        self.assertEqual(from_file, expected)

    def test_conversion_is_deterministic_and_does_not_modify_the_input(self):
        source = with_condition({"bad key!": 1, "x": [1]})
        before = json.dumps(source, ensure_ascii=False)

        first, second = convert_v1(source), convert_v1(source)

        self.assertEqual(first.document, second.document)
        self.assertEqual(first.world_spec, second.world_spec)
        self.assertEqual(first.report, second.report)
        self.assertEqual(json.dumps(source, ensure_ascii=False), before)

    def test_result_can_be_stored(self):
        result = convert_v1(DOCUMENTED_EXAMPLE)
        with tempfile.TemporaryDirectory() as tmpdir:
            store = DocumentStore(Path(tmpdir))
            store.create_project("owner", result.world_spec, "imported")
            revision = store.create_npc("owner", result.world_spec.project_id, result.document, "v1 import")

        self.assertEqual(revision.document, result.document)


class ConditionConversionTests(unittest.TestCase):
    def test_supported_condition_shapes(self):
        cases = (
            ({"rep": {"operator": ">=", "value": 5}}, [("rep", ">=", "5")]),
            ({"rep": {"op": "lt", "value": "5"}}, [("rep", "<", "5")]),
            ({"rep": {">=": 1, "<=": 9}}, [("rep", ">=", "1"), ("rep", "<=", "9")]),
            ({"rep": {"min": 1, "max": 9}}, [("rep", ">=", "1"), ("rep", "<=", "9")]),
            ({"rep": ">= 10"}, [("rep", ">=", "10")]),
            ({"rep": "<2.5"}, [("rep", "<", "2.5")]),
            ({"rep": "=3"}, [("rep", "==", "3")]),
            ({"quest": "!= done"}, [("quest", "!=", "done")]),
            ({"has_key": True}, [("has_key", "==", "true")]),
            ({"has_key": "False"}, [("has_key", "==", "false")]),
            ({"quest": "completed"}, [("quest", "==", "completed")]),
            ({"quest": "'7'"}, [("quest", "==", "7")]),
            ({"min_trust": 5}, [("trust", ">=", "5")]),
            ({"max_heat": "3"}, [("heat", "<=", "3")]),
            ({"condition": "player.rep >= 10"}, [("player.rep", ">=", "10")]),
            ({"ratio": 0.00001}, [("ratio", "==", "0.00001")]),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                result = convert_v1(with_condition(raw))
                self.assertEqual(converted_conditions(result), expected)
                self.assertFalse(result.report["conversion"]["lost_game_logic"])
                self.assertNotIn("unknown_variable", codes(result))
                self.assertNotIn("invalid_value", codes(result))

    def test_assumed_comparisons_are_announced(self):
        for raw, expected in (({"rep": 10}, "assumed '=='"), ({"min_rep": 10}, "read 'min_rep'")):
            with self.subTest(raw=raw):
                warnings = " ".join(convert_v1(with_condition(raw)).report["warnings"])
                self.assertIn(expected, warnings)

    def test_unconvertible_conditions_are_listed_and_block_ready(self):
        for raw in (
            {"items": ["key", "map"]},
            {"rep": None},
            {"rep": {"between": [1, 2]}},
            {"rep": {"operator": "~=", "value": 1}},
            {"rep": {"operator": ">=", "value": 1, "extra": 2}},
            {"condition": "has the key and trusts you"},
            {"rep": ""},
            {"rep": 2**40},
            {"rep": float("inf")},
            {"quest": ">= later"},
            "needs the key",
            [{"rep": 1}],
        ):
            with self.subTest(raw=raw):
                result = convert_v1(with_condition(raw))
                conversion = result.report["conversion"]
                self.assertEqual(converted_conditions(result), [])
                self.assertTrue(conversion["lost_game_logic"], conversion["warnings"])
                self.assertEqual(result.report["production_readiness"], "NEEDS_REVIEW")
                self.assertEqual(result.report["issues"], [], "the document itself is valid")
                self.assertTrue(any("dropped" in warning for warning in result.report["warnings"]))

    def test_compound_expressions_are_lost_instead_of_read_literally(self):
        # Read literally, the first would always be true and the second never.
        for raw in (
            {"condition": "faction != empire && rep > 5"},
            {"condition": "faction == rebels or rep > 5"},
            {"quest": "!completed"},
            {"rep": "10~20"},
            {"rep": ">= 10 and <= 20"},
            {"quest": "done OR failed"},
            {"quest": "a || b"},
            {"quest": "a & b"},
            {"state": "(done)"},
            {"quest": "'a and b'"},
            {"faction": {"operator": "==", "value": "rebels || empire"}},
            {"faction": {"==": "x>y"}},
            {"rep": "== >= 5"},
            {"rep > 5": True},
            {"has_key and has_map": True},
            {"!hostile": True},
            {"a&&b": {"operator": "==", "value": 1}},
            {"condition": "has_key and has_map == true"},
        ):
            with self.subTest(raw=raw):
                result = convert_v1(with_condition(raw))
                self.assertEqual(converted_conditions(result), [])
                # The last case does not parse as one comparison at all.
                expected = (
                    "its meaning could not be determined"
                    if raw == {"condition": "has_key and has_map == true"}
                    else convert_v1_module.COMPOUND_REASON
                )
                self.assertEqual([loss.reason for loss in result.import_losses], [expected])
                self.assertEqual(result.report["production_readiness"], "NEEDS_REVIEW")
                self.assertEqual(result.world_spec.variables, [], "a lost condition declares nothing")

    def test_a_compound_loss_says_what_to_do_about_a_false_alarm(self):
        (loss,) = convert_v1(with_condition({"band": "rock and roll"})).import_losses

        self.assertIn("compound or unsupported expression", loss.reason)
        self.assertIn("평범한 값이면 조건을 다시 넣거나 확인 처리하세요", loss.reason)

    def test_words_that_merely_contain_and_or_are_ordinary_values(self):
        for raw in ({"sword": "android"}, {"has_key_and_map": True}, {"color": "orange"}, {"order": "bandit"}):
            with self.subTest(raw=raw):
                result = convert_v1(with_condition(raw))
                self.assertEqual(len(converted_conditions(result)), 1)
                self.assertEqual(result.import_losses, [])

    def test_one_bad_entry_does_not_lose_the_others(self):
        result = convert_v1(with_condition({"rep": 1, "items": []}))

        self.assertEqual(converted_conditions(result), [("rep", "==", "1")])
        self.assertTrue(result.report["conversion"]["lost_game_logic"])

    def test_invalid_variable_names_are_renamed_consistently_and_kept_apart(self):
        blueprint = with_condition({"has key": True, "has-key": True, "호감도": 3, "1st": True})
        blueprint["dialogue_system"]["nodes"]["root"]["options"].append(v1_option("trust", {"has key": False}))

        result = convert_v1(blueprint)

        first = [condition.var for condition in result.document.nodes[0].options[0].conditions]
        self.assertEqual(len(set(first)), 4)
        self.assertEqual(result.document.nodes[0].options[1].conditions[0].var, first[0])
        self.assertEqual(result.report["issues"], [])
        self.assertEqual(len([w for w in result.report["warnings"] if w.startswith("renamed variable")]), 4)

    def test_mixed_types_become_one_type(self):
        blueprint = with_condition({"mood": True, "level": 1})
        blueprint["dialogue_system"]["nodes"]["root"]["options"].append(
            v1_option("trust", {"mood": "angry", "level": ">= 1.5"})
        )

        result = convert_v1(blueprint)

        types = {item.key: item.type for item in result.world_spec.variables}
        self.assertEqual(types, {"mood": "string", "level": "float"})
        self.assertEqual(result.report["issues"], [])

    def test_ordering_on_a_variable_forced_to_string_is_dropped(self):
        blueprint = with_condition({"mood": "angry"})
        blueprint["dialogue_system"]["nodes"]["root"]["options"].append(v1_option("trust", {"mood": ">= 3"}))

        result = convert_v1(blueprint)

        self.assertEqual(result.report["conversion"]["conditions_dropped"], 1)
        self.assertTrue(result.report["conversion"]["lost_game_logic"])
        self.assertEqual(result.report["issues"], [])

    def test_more_conditions_than_an_option_holds(self):
        result = convert_v1(with_condition({f"v{i}": True for i in range(25)}))

        self.assertEqual(len(converted_conditions(result)), 20)
        self.assertEqual(result.report["conversion"]["conditions_dropped"], 5)
        self.assertEqual(len(result.world_spec.variables), 20, "dropped conditions declare nothing")


class ImportLossTests(unittest.TestCase):
    """design-v2 1.3.3: a lost condition keeps the NPC at NEEDS_REVIEW until it is resolved."""

    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.root = Path(tmpdir.name)
        self.result = convert_v1(with_condition({"items": ["key"], "rep": 1}))
        self.store = DocumentStore(self.root)
        self.store.create_project("owner", self.result.world_spec, "imported")
        self.pid = self.result.world_spec.project_id
        self.npc_id = self.result.document.npc_id
        self.store.create_npc(
            "owner", self.pid, self.result.document, "v1 import", import_losses=self.result.import_losses
        )

    def latest(self):
        return DocumentStore(self.root).get_npc("owner", self.pid, self.npc_id)

    def revalidate(self, revision) -> dict:
        return validate_npc(revision.document, self.result.world_spec, import_losses=revision.import_losses)

    def save(self, change):
        current = self.latest()
        document = current.document.model_copy(deep=True)
        change(document)
        return self.store.save_npc("owner", self.pid, document, current.revision_id, "edit")

    def test_losses_name_the_option_the_original_condition_and_the_reason(self):
        (loss,) = self.result.import_losses

        self.assertEqual((loss.node_id, loss.option_id, loss.location), ("root", "opt_1", "nodes.root.options.opt_1"))
        self.assertEqual(loss.condition, '{"items": ["key"]}')
        self.assertTrue(loss.reason)
        self.assertEqual([item.var for item in loss.kept_conditions], ["rep"])
        self.assertEqual(self.result.report["import_losses"], [loss.model_dump(mode="json")])

    def test_a_later_revision_stays_needs_review_when_validated_again(self):
        self.assertEqual(self.revalidate(self.latest())["production_readiness"], "NEEDS_REVIEW")

        self.save(lambda document: setattr(document.nodes[1], "text", "새 대사"))
        report = self.revalidate(self.latest())

        self.assertEqual(self.latest().revision_id, "r2")
        self.assertEqual(report["issues"], [], "the document alone looks fine")
        self.assertEqual(report["production_readiness"], "NEEDS_REVIEW")
        self.assertEqual(len(report["import_losses"]), 1)
        self.assertTrue(any("lost in import" in warning for warning in report["warnings"]))

    def test_adding_a_condition_to_the_option_resolves_the_loss_for_good(self):
        self.save(lambda document: document.nodes[0].options[0].conditions.append(
            Condition(var="rep", op=">", value="0")))

        self.assertEqual(self.latest().import_losses, [])
        self.assertEqual(self.revalidate(self.latest())["production_readiness"], "READY")
        # Taking the new condition out again does not bring the old loss back.
        self.save(lambda document: document.nodes[0].options[0].conditions.pop())
        self.assertEqual(self.latest().import_losses, [])
        # The imported revision itself still records what was lost.
        self.assertEqual(len(self.store.get_npc("owner", self.pid, self.npc_id, "r1").import_losses), 1)

    def test_removing_the_option_resolves_the_loss(self):
        def remove(document):
            document.nodes[0].options.clear()
            document.nodes[0].is_end = True
            del document.nodes[1]

        self.save(remove)

        self.assertEqual(self.latest().import_losses, [])
        self.assertEqual(self.revalidate(self.latest())["production_readiness"], "READY")

    def test_only_removing_a_kept_condition_does_not_resolve_it(self):
        self.save(lambda document: document.nodes[0].options[0].conditions.clear())

        self.assertEqual(len(self.latest().import_losses), 1)

    def test_validation_alone_applies_resolution(self):
        edited = self.result.document.model_copy(deep=True)
        edited.nodes[0].options[0].conditions = [Condition(var="rep", op="==", value="2")]

        report = validate_npc(edited, self.result.world_spec, import_losses=self.result.import_losses)

        self.assertEqual(report["import_losses"], [])
        self.assertEqual(report["production_readiness"], "READY")

    def test_a_damaged_loss_list_is_an_error_not_an_empty_list(self):
        path = next(self.root.rglob("npcs/*/r1.json"))
        for damaged in ("none", [{"location": "x"}], 5):
            with self.subTest(damaged=damaged):
                record = json.loads(path.read_text(encoding="utf-8"))
                record["import_losses"] = damaged
                path.write_text(json.dumps(record), encoding="utf-8")
                with self.assertRaises(CorruptDocumentError):
                    self.latest()

    def test_many_losses_on_one_option_are_summarized_and_still_block_ready(self):
        result = convert_v1(with_condition({f"v{i}": [i] for i in range(60)}))

        self.assertEqual(len(result.import_losses), 20)
        self.assertEqual(result.import_losses[-1].condition, "41 more conditions")
        self.assertEqual(result.report["production_readiness"], "NEEDS_REVIEW")


class OldFormatTests(unittest.TestCase):
    def test_empty_next_node_id_becomes_one_end_node_per_state(self):
        blueprint = sample()
        blueprint["dialogue_system"]["nodes"]["root"]["options"] += [v1_option(""), v1_option("  ")]
        blueprint["dialogue_system"]["nodes"]["trust"]["options"] = [v1_option("")]

        result = convert_v1(blueprint)

        added = [node for node in result.document.nodes if node.text == END_NODE_TEXT]
        self.assertEqual(
            [(node.id, node.state_context, node.is_end) for node in added],
            [("v1_end", "Idle", True), ("v1_end_2", "Trusting", True)],
        )
        self.assertEqual(result.report["conversion"]["added_end_nodes"], 2)
        self.assertEqual(codes(result), ["placeholder_line"] * 2)
        self.assertEqual(result.report["production_readiness"], "NEEDS_REVIEW")
        # The lint stays until the line is rewritten, unlike the one-off conversion warning.
        edited = result.document.model_copy(deep=True)
        edited.nodes[-1].text = "그럼 이만."
        again = validate_npc(edited, result.world_spec)
        self.assertEqual([item["code"] for item in again["issue_details"]], ["placeholder_line"])

    def test_added_end_node_id_avoids_existing_ids_and_depth_allows_for_it(self):
        blueprint = sample()
        nodes = blueprint["dialogue_system"]["nodes"]
        nodes["v1_end"] = v1_node("Trusting", [v1_option("")])
        nodes["trust"]["options"] = [v1_option("v1_end")]

        result = convert_v1({"blueprint": blueprint, "input": {"max_dialogue_depth": 3}})

        self.assertIn("v1_end_2", [node.id for node in result.document.nodes])
        self.assertNotIn("depth_exceeded", codes(result))

    def test_depth_from_the_request_is_still_checked(self):
        result = convert_v1({"blueprint": sample(), "input": {"max_dialogue_depth": 1}})

        self.assertIn("depth_exceeded", codes(result))

    def test_cycles_unreachable_nodes_and_unknown_states_are_reported_not_repaired(self):
        blueprint = sample()
        nodes = blueprint["dialogue_system"]["nodes"]
        nodes["trust"]["options"] = [v1_option("root")]
        nodes["orphan"] = v1_node("Angry")

        result = convert_v1(blueprint)

        self.assertTrue({"cycle", "unreachable_node", "unknown_state"} <= set(codes(result)))
        self.assertEqual(result.report["production_readiness"], "FAILED")
        self.assertEqual(len(result.document.nodes), 3)
        self.assertNotIn("state_mismatch", codes(result))

    def test_broken_links_stay_broken(self):
        blueprint = sample()
        blueprint["dialogue_system"]["nodes"]["root"]["options"].append(v1_option("없는 노드"))

        self.assertIn("broken_link", codes(convert_v1(blueprint)))

    def test_non_ascii_and_spaced_node_ids_are_renamed_with_links(self):
        blueprint = sample()
        blueprint["dialogue_system"] = {
            "root_node": "시작 노드",
            "nodes": {"시작 노드": v1_node("Idle", [v1_option("끝-1")]), "끝-1": v1_node("Trusting")},
        }

        result = convert_v1(blueprint)

        self.assertEqual(result.report["issues"], [])
        self.assertEqual(result.document.nodes[0].options[0].next_node_id, result.document.nodes[1].id)
        self.assertEqual(len([w for w in result.report["warnings"] if w.startswith("renamed node")]), 2)

    def test_missing_base_states_come_from_the_nodes(self):
        blueprint = sample()
        del blueprint["npc_profile"]["base_states"]

        result = convert_v1(blueprint)

        self.assertEqual(result.world_spec.states, ["Idle", "Trusting"])
        self.assertEqual(result.report["issues"], [])


class BonusLineTests(unittest.TestCase):
    def convert_bonus(self, bonus):
        return convert_v1({"blueprint": sample(), "bonus_assets": bonus})

    def test_shapes_the_v1_bulk_generator_could_save(self):
        for bonus, expected in (
            (["a", " b "], ["a", "b"]),
            ('["a"]', ["a"]),
            ({"dialogues": ["a"]}, ["a"]),
            ([{"speaker": "npc", "text": "a"}, {"line_ko": "b"}], ["a", "b"]),
            ([], []),
            (None, []),
        ):
            with self.subTest(bonus=bonus):
                self.assertEqual([line.text for line in self.convert_bonus(bonus).document.ambient_lines], expected)

    def test_unusable_lines_are_listed_without_cutting_text_or_blocking_ready(self):
        result = self.convert_bonus(["ok", "a" * 501, {"a": "x", "b": "y"}, 7, ""])

        self.assertEqual([line.text for line in result.document.ambient_lines], ["ok"])
        self.assertEqual(len([w for w in result.report["warnings"] if w.startswith("bonus_assets")]), 4)
        self.assertFalse(result.report["conversion"]["lost_game_logic"])
        self.assertEqual(result.report["production_readiness"], "READY")
        self.assertIn("not a list", " ".join(self.convert_bonus("plain prose").report["warnings"]))

    def test_only_the_first_hundred_lines_are_kept(self):
        result = self.convert_bonus([f"line {i}" for i in range(130)])

        self.assertEqual(len(result.document.ambient_lines), 100)


class IntoExistingProjectTests(unittest.TestCase):
    def base(self, **changes) -> WorldSpec:
        data = {
            "schema_version": "2.0",
            "project_id": "prj_town",
            "states": ["Idle", "Hostile"],
            "factions": ["guards"],
            "variables": [{"key": "rep", "type": "string", "default": "x"}],
            "actions": ["open_shop"],
        }
        return WorldSpec.model_validate({**data, **changes})

    def test_the_spec_is_extended_and_existing_entries_are_kept(self):
        base = self.base()
        before = base.model_dump()

        result = convert_v1(with_condition({"rep": 3, "gold": 5}), world_spec=base)

        self.assertEqual(base.model_dump(), before)
        self.assertEqual(result.world_spec.project_id, "prj_town")
        self.assertEqual(result.world_spec.states, ["Idle", "Hostile", "Trusting"])
        self.assertEqual(result.world_spec.factions, ["guards", "Archive Wardens"])
        self.assertEqual(result.world_spec.actions, ["open_shop"])
        self.assertEqual(result.world_spec.variable_index()["rep"].type, "string")
        self.assertEqual(
            result.report["conversion"]["added_to_world_spec"],
            {"states": ["Trusting"], "factions": ["Archive Wardens"], "variables": ["gold"]},
        )
        self.assertEqual(result.report["issues"], [])

    def test_an_open_faction_list_stays_open(self):
        result = convert_v1(sample(), world_spec=self.base(factions=[]))

        self.assertEqual(result.world_spec.factions, [])

    def test_values_that_do_not_fit_an_existing_type_are_dropped(self):
        base = self.base(variables=[{"key": "rep", "type": "bool", "default": False}])

        result = convert_v1(with_condition({"rep": 3}), world_spec=base)

        self.assertTrue(result.report["conversion"]["lost_game_logic"])
        self.assertEqual(converted_conditions(result), [])

    def test_a_spec_that_cannot_hold_more_states_is_an_error(self):
        base = self.base(states=[f"s{i}" for i in range(50)])

        with self.assertRaises(ConversionError):
            convert_v1(sample(), world_spec=base)


class FileNameConversionTests(unittest.TestCase):
    @staticmethod
    def named(system_name):
        blueprint = sample()
        blueprint["npc_profile"]["system_name"] = system_name
        return blueprint

    def assert_renamed(self, result, expected):
        self.assertEqual(result.document.npc_id, expected)
        self.assertEqual(result.document.nodes[0].loc_key, f"npc.{expected}.root")
        self.assertTrue(any("npc_id" in warning for warning in result.report["warnings"]))
        self.assertEqual(result.report["production_readiness"], "READY")

    def test_reserved_and_case_colliding_names_get_a_suffix(self):
        self.assert_renamed(convert_v1(self.named("con")), "con_npc")
        self.assert_renamed(convert_v1(self.named("Guard"), existing_npc_ids=["guard"]), "Guard_npc")
        self.assert_renamed(
            convert_v1(self.named("Guard"), existing_npc_ids=["guard", "GUARD_NPC"]), "Guard_npc_npc"
        )
        # The same id is not renamed: creating it again is a conflict the caller must see.
        self.assertEqual(convert_v1(self.named("guard"), existing_npc_ids=["guard"]).document.npc_id, "guard")

    def test_long_names_are_shortened(self):
        result = convert_v1(self.named("x" * 120), project_id="p" * 90)

        self.assertEqual(len(result.document.npc_id), 64)
        self.assertEqual(len(result.world_spec.project_id), 48)
        self.assertEqual(len([w for w in result.report["warnings"] if w.startswith("shortened")]), 2)

    def test_an_explicit_npc_id_is_not_rewritten(self):
        self.assertEqual(convert_v1(sample(), npc_id="con").document.npc_id, "con")
        with self.assertRaises(ConversionError):
            convert_v1(sample(), npc_id="n" * 65)


class BadInputTests(unittest.TestCase):
    def test_unpaired_surrogates_never_reach_messages(self):
        surrogate = chr(0xD800)
        for bundle in (
            {"blueprint": with_condition({"quest": surrogate, "x" + surrogate: [1]})},
            {"blueprint": with_condition(surrogate)},
            {"blueprint": {**sample(), "extra" + surrogate: 1}},
            {"blueprint": sample(), "bonus_assets": [{"a": surrogate, "b": "y"}]},
        ):
            result = convert_v1(bundle)
            json.dumps(result.report, ensure_ascii=False).encode("utf-8")
        broken = sample()
        broken["dialogue_system"]["nodes"] = {surrogate: []}
        with self.assertRaises(ConversionError) as raised:
            convert_v1(broken)
        str(raised.exception).encode("utf-8")

    def test_oversized_blueprints_are_rejected_before_any_conversion_work(self):
        too_many_nodes = sample()
        too_many_nodes["dialogue_system"]["nodes"] = {f"n{i}": v1_node("Idle") for i in range(501)}
        too_many_options = sample()
        too_many_options["dialogue_system"]["nodes"]["root"]["options"] = [v1_option("trust")] * 101
        for blueprint, expected in ((too_many_nodes, "501 nodes"), (too_many_options, "101 options")):
            with self.subTest(expected=expected), patch.object(
                convert_v1_module, "_build_nodes", side_effect=AssertionError("conversion started")
            ):
                with self.assertRaisesRegex(ConversionError, expected):
                    convert_v1(blueprint)

    def test_unconvertible_input_raises_conversion_error_with_a_reason(self):
        too_long = sample()
        too_long["npc_profile"]["display_name"] = "a" * 201
        for source in (
            "not json",
            "[1]",
            None,
            7,
            {},
            {"blueprint": "{}"},  # what a failed v1 design stage saved
            {"blueprint": "nope"},
            {"npc_profile": {}, "dialogue_system": {"root_node": "r", "nodes": {}}},
            {"npc_profile": [], "dialogue_system": {}},
            {"npc_profile": {}, "dialogue_system": {"nodes": {"a": []}}},
            {"npc_profile": {}, "dialogue_system": {"nodes": {"a": {"options": "x"}}}},
            too_long,
        ):
            with self.subTest(source=str(source)[:60]):
                with self.assertRaises(ConversionError) as raised:
                    convert_v1(source)
                self.assertTrue(str(raised.exception))

    def test_unreadable_files_raise_conversion_error(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            binary = Path(tmpdir) / "binary.json"
            binary.write_bytes(b"\xff\xfe\x00")
            for path in (binary, Path(tmpdir) / "missing.json", Path(tmpdir)):
                with self.subTest(path=path.name), self.assertRaises(ConversionError):
                    convert_v1_file(path)

    def test_randomly_damaged_bundles_never_raise_anything_else(self):
        junk = [None, True, 0, -1, 1e999, "", "x", "a" * 5000, [], [None], {}, {"a": {}}, [["x"]], "\ud800"]

        def containers(value, found):
            if isinstance(value, (dict, list)):
                found.append(value)
                for child in value.values() if isinstance(value, dict) else value:
                    containers(child, found)
            return found

        randomizer = random.Random(2026)
        converted = 0
        for round_number in range(1500):
            bundle = {
                "blueprint": json.loads(json.dumps(DOCUMENTED_EXAMPLE)),
                "bonus_assets": ["a", {"text": "b"}],
                "input": {"max_dialogue_depth": 3},
            }
            for _ in range(randomizer.randint(1, 3)):
                target = randomizer.choice(containers(bundle, []))
                keys = list(target) if isinstance(target, dict) else list(range(len(target)))
                if not keys:
                    continue
                key = randomizer.choice(keys)
                if randomizer.random() < 0.2:
                    del target[key]
                else:
                    target[key] = json.loads(json.dumps(randomizer.choice(junk)))
            try:
                result = convert_v1(bundle)
            except ConversionError as exc:
                str(exc).encode("utf-8")
                continue
            except Exception as exc:
                self.fail(f"round {round_number}: {type(exc).__name__}: {exc} for {bundle}")
            converted += 1
            NpcDocument.model_validate(result.document.model_dump())
            # What an API response or a stored file needs.
            json.dumps(result.report, ensure_ascii=False).encode("utf-8")
            result.document.model_dump_json().encode("utf-8")
        self.assertGreater(converted, 100, "the damage should leave some bundles convertible")


if __name__ == "__main__":
    unittest.main()
