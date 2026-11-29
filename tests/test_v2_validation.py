import itertools
import json
import unittest

from npcdoc.ids import assign_loc_keys
from npcdoc.models import Condition, NpcDocument, WorldSpec
from tests.v2_fixtures import node, npc_data, option, world_spec_data
from validation import validate_npc
from validation import simulate as simulate_module
from validation.normalize import normalize_state_transitions
from validation.rules import conditions_satisfiable
from validation.simulate import simulate


def codes(report) -> list[str]:
    return [item["code"] for item in report["issue_details"]]


def report_for(mutate=None, **options) -> dict:
    data = npc_data()
    if mutate:
        mutate(data)
    return validate_npc(data, world_spec_data(), **options)


def chain(length: int) -> dict:
    data = npc_data()
    data["root_node"] = "n0"
    data["nodes"] = [
        node(f"n{i}", [option("next", f"n{i + 1}")]) if i < length - 1 else node(f"n{i}", is_end=True)
        for i in range(length)
    ]
    return data


class ReportFormatTests(unittest.TestCase):
    def test_valid_document_is_ready(self):
        report = report_for(max_depth=2)

        self.assertEqual(report["issues"], [])
        self.assertEqual(report["production_readiness"], "READY")
        self.assertEqual(report["status"], "PASSED")
        self.assertEqual(report["overall_score"], 100)
        self.assertEqual(report["issues_by_severity"], {"critical": [], "major": [], "minor": []})
        self.assertTrue(report["schema_valid"])
        self.assertTrue(report["dialogue_tree_valid"])
        json.dumps(report)

    def test_report_keeps_the_v1_fields_and_grades(self):
        def mutate(data):
            data["nodes"][1]["is_end"] = False  # one major
            data["nodes"][2]["text"] = "a" * 301  # one minor

        report = report_for(mutate)

        self.assertEqual(report["production_readiness"], "NEEDS_REVIEW")
        self.assertEqual(report["status"], "FAILED")
        self.assertEqual(report["issue_count"], 2)
        self.assertEqual(report["overall_score"], 100 - 15 - 5)
        self.assertEqual(len(report["issues_by_severity"]["major"]), 1)
        self.assertEqual(len(report["issues_by_severity"]["minor"]), 1)
        self.assertEqual(set(report["issues"]), set(sum(report["issues_by_severity"].values(), [])))

    def test_reference_and_graph_problems_are_reported_together(self):
        def mutate(data):
            data["nodes"][1]["state_context"] = "Angry"
            data["nodes"][0]["options"][0]["effects"] = [{"action": "explode"}]
            data["nodes"].append(node("orphan", is_end=True))

        report = report_for(mutate)

        self.assertTrue({"unknown_state", "unknown_action", "unreachable_node"} <= set(codes(report)))
        self.assertEqual(report["production_readiness"], "FAILED")
        self.assertTrue(report["schema_valid"])

    def test_malformed_input_returns_a_report_instead_of_raising(self):
        valid_spec = world_spec_data()
        for document, spec in (
            (None, valid_spec),
            ([], valid_spec),
            ("not a document", valid_spec),
            ({}, {}),
            (npc_data(), None),
            ({**npc_data(), "nodes": [None, 1, "x"]}, valid_spec),
            ({**npc_data(), "nodes": {"root": {}}}, valid_spec),
        ):
            with self.subTest(document=str(document)[:40]):
                report = validate_npc(document, spec)
                self.assertEqual(report["production_readiness"], "FAILED")
                self.assertFalse(report["schema_valid"])
                self.assertFalse(report["dialogue_tree_valid"])
                json.dumps(report)

    def test_edited_model_instances_are_revalidated(self):
        spec = WorldSpec.model_validate(world_spec_data())
        document = NpcDocument.model_validate(npc_data())
        document.nodes[1].id = "root"

        self.assertIn("schema_error", codes(validate_npc(document, spec)))

    def test_same_input_gives_the_same_report(self):
        self.assertEqual(json.dumps(report_for()), json.dumps(report_for()))


class PortedV1SemanticTests(unittest.TestCase):
    """The cases of test_blueprint_semantics_reject_invalid_states_links_cycles_or_depth and
    test_qa_agent_flags_invalid_assets, in the v2 format. v1's sandbox turn order has no v2
    counterpart because the sandbox was removed."""

    def assert_failed(self, report, code):
        self.assertIn(code, codes(report))
        self.assertEqual(report["production_readiness"], "FAILED")
        self.assertEqual(report["status"], "FAILED")

    def test_unknown_state(self):
        self.assert_failed(report_for(lambda data: data["nodes"][0].update(state_context="Unknown")), "unknown_state")

    def test_duplicate_states(self):
        spec = world_spec_data()
        spec["states"] = ["Idle", "Idle", "Trusting"]
        self.assert_failed(validate_npc(npc_data(), spec), "schema_error")

    def test_empty_link_target(self):
        self.assert_failed(
            report_for(lambda data: data["nodes"][0]["options"][0].update(next_node_id="")), "schema_error"
        )

    def test_missing_link_target(self):
        report = report_for(lambda data: data["nodes"][0]["options"][0].update(next_node_id="gone"))
        self.assert_failed(report, "broken_link")

    def test_missing_root(self):
        report = report_for(lambda data: data.update(root_node="gone"))
        self.assert_failed(report, "missing_root")
        self.assertEqual(report["simulation"][0]["status"], "skipped")

    def test_empty_profile_and_nodes(self):
        self.assert_failed(report_for(lambda data: data.update(profile={}, nodes=[])), "schema_error")

    def test_depth_overflow(self):
        self.assert_failed(report_for(max_depth=1), "depth_exceeded")

    def test_depth_is_the_longest_path_not_the_shortest(self):
        data = chain(4)
        data["nodes"][0]["options"].append(option("skip", "n3"))

        self.assertIn("depth_exceeded", codes(validate_npc(data, world_spec_data(), max_depth=3)))
        self.assertEqual(validate_npc(data, world_spec_data(), max_depth=4)["issues"], [])

    def test_unreachable_node(self):
        self.assert_failed(
            report_for(lambda data: data["nodes"].append(node("orphan", is_end=True))), "unreachable_node"
        )

    def test_cycle(self):
        def mutate(data):
            data["nodes"][2].update(options=[option("back", "root")], is_end=False, state_context="Idle")
            data["nodes"][0]["options"][1]["effects"] = []

        report = report_for(mutate, max_depth=3)

        self.assert_failed(report, "cycle")
        self.assertIn("root -> trust -> root", " ".join(report["issues"]))
        self.assertEqual(report["simulation"][0]["status"], "skipped")

    def test_self_loop_and_unreachable_cycle(self):
        for extra, link in (
            ([], ("bye", "bye")),
            ([node("x", [option("a", "y")]), node("y", [option("a", "x")])], None),
        ):
            def mutate(data):
                data["nodes"].extend(extra)
                if link:
                    data["nodes"][1].update(options=[option("again", link[1])], is_end=False)

            with self.subTest(link=link):
                self.assertIn("cycle", codes(report_for(mutate)))

    def test_longest_allowed_chain_does_not_hit_recursion_limits(self):
        report = validate_npc(chain(500), world_spec_data(), max_depth=500)

        self.assertEqual(report["issues"], [])
        self.assertEqual(report["simulation"][0]["max_depth"], 500)


class RuleTests(unittest.TestCase):
    def test_dead_end_and_end_with_options(self):
        self.assertEqual(codes(report_for(lambda data: data["nodes"][1].update(is_end=False))), ["dead_end"])
        self.assertEqual(codes(report_for(lambda data: data["nodes"][0].update(is_end=True))), ["end_with_options"])

    def test_option_without_set_state_cannot_reach_another_state(self):
        report = report_for(lambda data: data["nodes"][0]["options"][1].update(effects=[]))

        self.assertEqual(codes(report), ["state_mismatch"])
        self.assertEqual(report["production_readiness"], "NEEDS_REVIEW")
        self.assertFalse(report["dialogue_tree_valid"])

    def test_the_last_set_state_wins(self):
        effects = [{"action": "set_state", "state": "Trusting"}, {"action": "set_state", "state": "Guarded"}]
        report = report_for(lambda data: data["nodes"][0]["options"][1].update(effects=effects))

        self.assertEqual(codes(report), ["state_mismatch"])

    def test_project_action_may_change_state_so_it_is_only_a_warning(self):
        report = report_for(lambda data: data["nodes"][0]["options"][1].update(effects=[{"action": "open_shop"}]))

        self.assertEqual(report["issues"], [])
        self.assertEqual(report["production_readiness"], "READY")
        self.assertEqual(len(report["warnings"]), 1)

    def test_root_must_open_in_the_initial_state(self):
        report = report_for(lambda data: data["profile"].update(initial_state="Guarded"))

        self.assertEqual(codes(report), ["root_never_opens"])
        # design-v2 1.3.1: major, not critical, since a game may change state outside dialogue.
        self.assertEqual(report["issue_details"][0]["severity"], "major")
        self.assertEqual(report["production_readiness"], "NEEDS_REVIEW")
        self.assertEqual(report["simulation"][0]["path_count"], 0)

    def test_contradictory_conditions_are_reported(self):
        conditions = [
            {"var": "player.reputation", "op": ">", "value": "10"},
            {"var": "player.reputation", "op": "<", "value": "5"},
        ]
        report = report_for(lambda data: data["nodes"][0]["options"][0].update(conditions=conditions))

        self.assertEqual(codes(report), ["contradictory_conditions"])

    def test_satisfiability(self):
        spec_data = world_spec_data()
        spec_data["variables"].append({"key": "ratio", "type": "float", "default": 0})
        variables = WorldSpec.model_validate(spec_data).variable_index()
        keys = {"n": "player.reputation", "f": "ratio", "b": "quest.incinerator_key", "s": "player.title"}
        cases = (
            ("n > 5, n < 6", False),
            ("n > 5, n < 7", True),
            ("n >= 5, n <= 5", True),
            ("n >= 5, n <= 5, n != 5", False),
            ("n >= 1, n <= 3, n != 1, n != 2, n != 3", False),
            ("n >= 1, n <= 3, n != 1, n != 3", True),
            ("n == 1, n == 2", False),
            ("n == 1, n != 1", False),
            ("n == 4, n > 4", False),
            ("n > 2147483647", False),
            ("n < -2147483648", False),
            ("n > 10, n >= 3", True),
            ("f > 5, f < 6", True),
            ("f > 5, f < 5", False),
            ("f >= 5, f < 5", False),
            ("f >= 5, f <= 5", True),
            ("b == true, b == false", False),
            ("b != true, b != false", False),
            ("b != true", True),
            ("s == a, s == b", False),
            ("s != a, s != b", True),
            ("s == a, s != b", True),
            ("n > 10, f < 1", True),
        )
        for text, expected in cases:
            conditions = []
            for part in text.split(", "):
                short, op, value = part.split(" ")
                conditions.append(Condition(var=keys[short], op=op, value=value))
            with self.subTest(conditions=text):
                self.assertEqual(conditions_satisfiable(conditions, variables), expected)

    def test_int_satisfiability_matches_brute_force(self):
        variables = WorldSpec.model_validate(world_spec_data()).variable_index()
        tests = [(op, value) for op in ("==", "!=", ">", ">=", "<", "<=") for value in (0, 1, 2)]
        compare = {
            "==": lambda a, b: a == b, "!=": lambda a, b: a != b, ">": lambda a, b: a > b,
            ">=": lambda a, b: a >= b, "<": lambda a, b: a < b, "<=": lambda a, b: a <= b,
        }
        for combination in itertools.combinations(tests, 3):
            conditions = [Condition(var="player.reputation", op=op, value=str(value)) for op, value in combination]
            expected = any(all(compare[op](x, value) for op, value in combination) for x in range(-5, 8))
            self.assertEqual(conditions_satisfiable(conditions, variables), expected, combination)

    def test_long_lines_use_the_configured_limit(self):
        self.assertEqual(report_for(max_line_length=5)["production_readiness"], "NEEDS_REVIEW")
        self.assertEqual(set(codes(report_for(max_line_length=5))), {"long_line"})

    def test_duplicate_loc_keys(self):
        def mutate(data):
            data["nodes"][1]["loc_key"] = "npc.guard_kim.same"
            data["nodes"][2]["loc_key"] = "npc.guard_kim.same"

        self.assertEqual(codes(report_for(mutate)), ["duplicate_loc_key"])

    def test_assigned_loc_keys_pass(self):
        document = assign_loc_keys(NpcDocument.model_validate(npc_data()))

        self.assertEqual(validate_npc(document, world_spec_data())["issues"], [])


class NormalizeStateTransitionTests(unittest.TestCase):
    @staticmethod
    def implicit_transitions() -> NpcDocument:
        """v1 style: entering a node set the state, so no option says set_state."""
        data = npc_data()
        data["nodes"] = [
            node("root", [option("a", "guard"), option("b", "trust")]),
            node("guard", [option("c", "calm"), option("d", "stay")], state="Guarded"),
            node("stay", state="Guarded", is_end=True),
            node("trust", state="Trusting", is_end=True),
            node("calm", state="Idle", is_end=True),
        ]
        # An explicit but wrong transition is corrected by appending, so the last one wins.
        data["nodes"][0]["options"][1]["effects"] = [{"action": "set_state", "state": "Guarded"}]
        return NpcDocument.model_validate(data)

    def test_no_state_mismatch_remains_and_notes_count_the_changes(self):
        original = self.implicit_transitions()
        before = original.model_dump()
        self.assertEqual(codes(validate_npc(original, world_spec_data())).count("state_mismatch"), 3)

        normalized = normalize_state_transitions(original)
        report = validate_npc(normalized.document, world_spec_data(), notes=normalized.notes)

        self.assertEqual(original.model_dump(), before, "input must not be modified")
        self.assertEqual(report["issues"], [])
        self.assertEqual(len(normalized.notes), 3)
        self.assertEqual({item.code for item in normalized.notes}, {"auto_set_state"})
        self.assertEqual(report["production_readiness"], "READY")
        self.assertEqual(report["overall_score"], 100)
        self.assertEqual(report["issue_count"], 0)
        self.assertEqual([item["severity"] for item in report["info_details"]], ["info"] * 3)
        self.assertIn("nodes.root.options.b.effects.1", " ".join(report["info"]))
        effects = normalized.document.nodes[0].options[1].effects
        self.assertEqual([effect.state for effect in effects], ["Guarded", "Trusting"])
        self.assertEqual(normalized.document.nodes[1].options[1].effects, [], "same state needs nothing")

    def test_applying_it_twice_changes_nothing_more(self):
        first = normalize_state_transitions(self.implicit_transitions())
        second = normalize_state_transitions(first.document)

        self.assertEqual(second.document, first.document)
        self.assertEqual(second.notes, [])

    def test_options_with_a_project_action_are_not_touched(self):
        data = npc_data()
        data["nodes"][0]["options"][1]["effects"] = [{"action": "open_shop"}]
        document = NpcDocument.model_validate(data)

        normalized = normalize_state_transitions(document)

        self.assertEqual(normalized.document, document)
        self.assertEqual(normalized.notes, [])
        self.assertEqual(len(validate_npc(normalized.document, world_spec_data())["warnings"]), 1)

    def test_broken_links_and_full_effect_lists_are_left_for_the_validator(self):
        data = npc_data()
        data["nodes"][0]["options"][0]["next_node_id"] = "gone"
        data["nodes"][0]["options"][1]["effects"] = [{"action": "give_item", "item_id": f"i{n}"} for n in range(20)]
        document = NpcDocument.model_validate(data)

        normalized = normalize_state_transitions(document)

        self.assertEqual(normalized.document, document)
        NpcDocument.model_validate(normalized.document.model_dump())
        self.assertIn("state_mismatch", codes(validate_npc(normalized.document, world_spec_data())))


class SimulationTests(unittest.TestCase):
    def setUp(self):
        self.spec = WorldSpec.model_validate(world_spec_data())

    def run_simulation(self, data, **options):
        return simulate(NpcDocument.model_validate(data), self.spec, **options)

    def test_defaults_leave_the_locked_branch_closed_and_a_scenario_opens_it(self):
        default, unlocked = report_for(
            scenarios=[{"name": "has key", "variables": {"quest.incinerator_key": "true"}}]
        )["simulation"]

        self.assertEqual((default["path_count"], default["max_depth"]), (1, 2))
        self.assertEqual(default["unvisited_nodes"], ["trust"])
        self.assertEqual(default["ending_nodes"], ["bye"])
        self.assertEqual(default["state_transitions"], [])
        self.assertEqual(unlocked["scenario"], "has key")
        self.assertEqual(unlocked["path_count"], 2)
        self.assertEqual(unlocked["unvisited_nodes"], [])
        self.assertEqual(
            unlocked["state_transitions"],
            [{"from": "Idle", "to": "Trusting", "node_id": "root", "option_id": "opt_key"}],
        )

    def test_set_variable_changes_what_opens_later(self):
        has_key = [{"var": "player.reputation", "op": ">=", "value": "5"}]
        gain = [{"action": "set_variable", "key": "player.reputation", "value": "5"}]
        data = npc_data()
        data["nodes"] = [
            node("root", [option("work", "mid", effects=gain), option("idle", "mid")]),
            node("mid", [option("reward", "prize", conditions=has_key)]),
            node("prize", is_end=True),
        ]

        result = self.run_simulation(data)

        # Two routes reach "mid" with different values; only one can continue.
        self.assertEqual(result["path_count"], 2)
        self.assertEqual(result["ending_nodes"], ["prize"])
        self.assertEqual(result["stuck_nodes"], ["mid"])

    def test_scenario_errors_are_reported_not_raised(self):
        for variables in ({"nope": "1"}, {"player.reputation": "many"}):
            with self.subTest(variables=variables):
                self.assertEqual(self.run_simulation(npc_data(), variables=variables)["status"], "skipped")

    def diamond_chain(self, layers):
        data = npc_data()
        data["root_node"] = "n0"
        data["nodes"] = [node(f"n{i}", [option("a", f"n{i + 1}"), option("b", f"n{i + 1}")]) for i in range(layers)]
        data["nodes"].append(node(f"n{layers}", is_end=True))
        return data

    def test_exponential_path_counts_are_computed_without_walking_each_path(self):
        result = self.run_simulation(self.diamond_chain(40))

        self.assertFalse(result["truncated"])
        self.assertEqual(result["path_count"], 2**40)
        self.assertFalse(result["path_count_capped"])

    def test_path_count_is_capped_to_what_javascript_can_hold(self):
        result = self.run_simulation(self.diamond_chain(60))

        self.assertEqual(result["path_count"], 2**53 - 1)
        self.assertTrue(result["path_count_capped"])

    def test_variables_no_condition_reads_do_not_multiply_configurations(self):
        data = self.diamond_chain(40)
        for position, item in enumerate(data["nodes"][:-1]):
            for value, choice in enumerate(item["options"]):
                choice["effects"] = [
                    {"action": "set_variable", "key": "player.reputation", "value": str(position * 2 + value)}
                ]

        result = self.run_simulation(data, max_configurations=100)

        self.assertFalse(result["truncated"])
        self.assertEqual(result["path_count"], 2**40)

    def test_exploration_limit_reports_truncation_without_partial_counts(self):
        result = self.run_simulation(self.diamond_chain(20), max_configurations=5)

        self.assertTrue(result["truncated"])
        self.assertIsNone(result["path_count"])
        self.assertIsNone(result["max_depth"])
        self.assertEqual(len(result["visited_nodes"]), 5)

    def test_default_limits_and_the_option_evaluation_limit(self):
        self.assertEqual((simulate_module.MAX_CONFIGURATIONS, simulate_module.MAX_TRANSITIONS), (10_000, 100_000))

        limited = self.run_simulation(self.diamond_chain(20), max_transitions=6)

        self.assertTrue(limited["truncated"])
        self.assertFalse(self.run_simulation(self.diamond_chain(20))["truncated"])
        for limits in ({"max_configurations": 0}, {"max_transitions": 0}):
            with self.subTest(limits=limits), self.assertRaises(ValueError):
                self.run_simulation(npc_data(), **limits)

    def test_report_passes_limits_to_every_simulation_but_checks_stay_complete(self):
        data = self.diamond_chain(20)
        report = validate_npc(
            data, world_spec_data(), scenarios=[{"name": "again", "variables": {}}], max_configurations=3
        )

        self.assertEqual([item["truncated"] for item in report["simulation"]], [True, True])
        self.assertEqual(report["issues"], [])

        data["nodes"].append(node("orphan", is_end=True))
        report = validate_npc(data, world_spec_data(), max_transitions=1)
        self.assertEqual(codes(report), ["unreachable_node"])


if __name__ == "__main__":
    unittest.main()
