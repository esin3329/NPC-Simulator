import unittest

from pydantic import ValidationError

from npcdoc.models import NpcDocument, WorldSpec, find_reference_problems, parse_npc_document, parse_value
from tests.v2_fixtures import node, npc_data, option, world_spec_data


def spec() -> WorldSpec:
    return WorldSpec.model_validate(world_spec_data())


class ValidDocumentTests(unittest.TestCase):
    def test_branching_document_with_condition_and_state_effect(self):
        document = parse_npc_document(npc_data(), spec())

        self.assertEqual([item.id for item in document.nodes], ["root", "bye", "trust"])
        self.assertEqual(document.initial_state(), "Idle")
        self.assertEqual(document.node_map()["root"].options[1].effects[0].state, "Trusting")

    def test_every_builtin_declared_and_custom_action(self):
        data = npc_data()
        data["profile"]["initial_state"] = "Guarded"
        data["nodes"][0]["options"][0]["conditions"] = [
            {"var": "player.reputation", "op": ">=", "value": "-5"},
            {"var": "player.title", "op": "!=", "value": ""},
        ]
        data["nodes"][0]["options"][0]["effects"] = [
            {"action": "set_variable", "key": "player.title", "value": ""},
            {"action": "set_variable", "key": "player.reputation", "value": "5"},
            {"action": "give_item", "item_id": "badge"},
            {"action": "start_quest", "key": "find_key"},
            # A project action needs no particular field; blank strings count as absent.
            {"action": "open_shop", "key": "", "item_id": ""},
        ]
        document = parse_npc_document(data, spec())

        self.assertEqual(document.initial_state(), "Guarded")
        self.assertIsNone(document.nodes[0].options[0].effects[4].key)

    def test_minimal_single_node_document_survives_a_round_trip(self):
        data = {
            "schema_version": "2.0",
            "npc_id": "hermit",
            "profile": {"system_name": "hermit", "display_name": "은둔자", "faction": "none"},
            "root_node": "root",
            "nodes": [node("root", is_end=True)],
            "ambient_lines": [{"id": "amb_1", "text": "조용하군."}],
        }
        minimal_spec = WorldSpec.model_validate({"schema_version": "2.0", "project_id": "p", "states": ["Idle"]})
        document = parse_npc_document(data, minimal_spec)

        self.assertEqual(NpcDocument.model_validate_json(document.model_dump_json()), document)

    def test_broken_links_are_left_to_the_graph_validator(self):
        data = npc_data()
        data["nodes"][0]["options"][0]["next_node_id"] = "removed"

        self.assertEqual(parse_npc_document(data, spec()).nodes[0].options[0].next_node_id, "removed")


class InvalidDocumentTests(unittest.TestCase):
    def assert_rejected(self, mutate, expected: str):
        data = npc_data()
        mutate(data)
        with self.assertRaises(ValidationError) as raised:
            parse_npc_document(data, spec())
        self.assertIn(expected, str(raised.exception))

    @staticmethod
    def first_option(data):
        return data["nodes"][0]["options"][0]

    def test_unsupported_schema_version(self):
        self.assert_rejected(lambda data: data.update(schema_version="3.0"), "schema_version")

    def test_missing_schema_version(self):
        self.assert_rejected(lambda data: data.pop("schema_version"), "schema_version")

    def test_duplicate_node_id(self):
        self.assert_rejected(lambda data: data["nodes"].append(node("bye", is_end=True)), "duplicate node id 'bye'")

    def test_duplicate_option_id(self):
        self.assert_rejected(
            lambda data: data["nodes"][0]["options"].append(option("opt_greet", "bye")), "duplicate option id"
        )

    def test_undeclared_node_state(self):
        self.assert_rejected(lambda data: data["nodes"][1].update(state_context="Angry"), "undeclared state 'Angry'")

    def test_undeclared_initial_state(self):
        self.assert_rejected(lambda data: data["profile"].update(initial_state="Angry"), "profile.initial_state")

    def test_undeclared_faction(self):
        self.assert_rejected(lambda data: data["profile"].update(faction="pirates"), "undeclared faction 'pirates'")

    def test_undeclared_condition_variable(self):
        self.assert_rejected(
            lambda data: self.first_option(data).update(conditions=[{"var": "player.gold", "op": "==", "value": "1"}]),
            "undeclared variable 'player.gold'",
        )

    def test_condition_value_of_the_wrong_type(self):
        self.assert_rejected(
            lambda data: self.first_option(data).update(
                conditions=[{"var": "player.reputation", "op": "==", "value": "many"}]
            ),
            "'many' is not a valid int value",
        )

    def test_ordering_operator_on_a_bool(self):
        self.assert_rejected(
            lambda data: self.first_option(data).update(
                conditions=[{"var": "quest.incinerator_key", "op": ">", "value": "false"}]
            ),
            "needs a numeric variable",
        )

    def test_unknown_operator(self):
        self.assert_rejected(
            lambda data: self.first_option(data).update(
                conditions=[{"var": "player.reputation", "op": "contains", "value": "1"}]
            ),
            "op",
        )

    def test_undeclared_action(self):
        self.assert_rejected(
            lambda data: self.first_option(data).update(effects=[{"action": "explode"}]), "undeclared action 'explode'"
        )

    def test_each_action_requires_its_fields(self):
        for effect, expected in (
            ({"action": "set_variable", "key": "player.reputation"}, "missing value"),
            ({"action": "set_variable"}, "missing key, value"),
            ({"action": "set_state", "state": ""}, "missing state"),
            ({"action": "give_item"}, "missing item_id"),
            ({"action": "start_quest"}, "missing key"),
        ):
            with self.subTest(effect=effect):
                self.assert_rejected(lambda data: self.first_option(data).update(effects=[effect]), expected)

    def test_set_state_to_undeclared_state(self):
        self.assert_rejected(
            lambda data: self.first_option(data).update(effects=[{"action": "set_state", "state": "Angry"}]),
            "undeclared state 'Angry'",
        )

    def test_set_variable_undeclared_or_mistyped(self):
        for effect, expected in (
            ({"action": "set_variable", "key": "player.gold", "value": "1"}, "undeclared variable"),
            ({"action": "set_variable", "key": "quest.incinerator_key", "value": "yes"}, "valid bool"),
        ):
            with self.subTest(effect=effect):
                self.assert_rejected(lambda data: self.first_option(data).update(effects=[effect]), expected)

    def test_v1_length_limits_are_kept(self):
        for label, mutate in (
            ("node text", lambda data: data["nodes"][0].update(text="a" * 4001)),
            ("option text", lambda data: self.first_option(data).update(text="a" * 501)),
            ("speaker", lambda data: data["nodes"][0].update(speaker="a" * 101)),
            ("display name", lambda data: data["profile"].update(display_name="a" * 201)),
            ("system name", lambda data: data["profile"].update(system_name="a" * 129)),
            ("tags", lambda data: data["profile"].update(personality_tags=["t"] * 51)),
            ("options", lambda data: data["nodes"][0].update(options=[option(f"o{i}", "bye") for i in range(101)])),
            ("nodes", lambda data: data.update(nodes=[node(f"n{i}", is_end=True) for i in range(501)])),
        ):
            with self.subTest(label=label):
                with self.assertRaises(ValidationError):
                    data = npc_data()
                    mutate(data)
                    parse_npc_document(data, spec())

    def test_ids_must_be_safe_ascii(self):
        for bad_id in ("", "has space", "dot.ted", "../up", "한글", "a" * 129):
            with self.subTest(bad_id=bad_id):
                self.assert_rejected(lambda data: data["nodes"][1].update(id=bad_id), "id")

    def test_unknown_fields_are_rejected(self):
        self.assert_rejected(lambda data: data["nodes"][0].update(dialogue_text="v1 field"), "dialogue_text")

    def test_empty_text_and_empty_node_list(self):
        self.assert_rejected(lambda data: data["nodes"][0].update(text="   "), "text")
        self.assert_rejected(lambda data: data.update(nodes=[]), "nodes")

    def test_all_reference_problems_are_collected(self):
        data = npc_data()
        data["profile"]["faction"] = "pirates"
        data["nodes"][1]["state_context"] = "Angry"
        data["nodes"][0]["options"][0]["effects"] = [{"action": "explode"}]
        document = NpcDocument.model_validate(data)

        codes = [problem.code for problem in find_reference_problems(document, spec())]

        self.assertEqual(sorted(codes), ["unknown_action", "unknown_faction", "unknown_state"])


class WorldSpecTests(unittest.TestCase):
    def test_invalid_world_specs(self):
        for label, mutate in (
            ("no states", lambda data: data.update(states=[])),
            ("duplicate state", lambda data: data.update(states=["Idle", "Idle"])),
            ("duplicate action", lambda data: data.update(actions=["a", "a"])),
            ("duplicate variable", lambda data: data["variables"].append(dict(data["variables"][0]))),
            ("bool as int", lambda data: data["variables"][0].update(default=True)),
            ("string as bool", lambda data: data["variables"][1].update(default="false")),
            ("int out of range", lambda data: data["variables"][0].update(default=2**31)),
            ("bad key", lambda data: data["variables"][0].update(key="player..x")),
            ("too many states", lambda data: data.update(states=[f"s{i}" for i in range(51)])),
        ):
            with self.subTest(label=label):
                data = world_spec_data()
                mutate(data)
                with self.assertRaises(ValidationError):
                    WorldSpec.model_validate(data)

    def test_value_parsing_is_strict(self):
        self.assertIs(parse_value("true", "bool"), True)
        self.assertEqual(parse_value("-12", "int"), -12)
        self.assertEqual(parse_value("1.5", "float"), 1.5)
        self.assertEqual(parse_value(" keep ", "string"), " keep ")
        for raw, kind in (("True", "bool"), ("1.5", "int"), ("2147483648", "int"), ("nan", "float"), ("1_000", "int"), ("１２", "int")):
            with self.subTest(raw=raw, kind=kind):
                with self.assertRaises(ValueError):
                    parse_value(raw, kind)


if __name__ == "__main__":
    unittest.main()
