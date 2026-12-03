import json
import unittest

from google.genai import types

from npcdoc.gemini_schema import (
    DEFAULT_BUDGET,
    DEFAULT_ENUM_BASELINE,
    DEMOTION_ORDER,
    GenerationBudget,
    build_npc_schema,
    choose_demotions,
    npc_response_schema,
    object_depth,
)
from npcdoc.models import NpcDocument, WorldSpec
from tests.v2_fixtures import npc_data, world_spec_data


def spec(**changes) -> WorldSpec:
    return WorldSpec.model_validate({**world_spec_data(), **changes})


def walk(schema):
    yield schema
    for child in schema.get("properties", {}).values():
        yield from walk(child)
    if "items" in schema:
        yield from walk(schema["items"])


def option_schema(schema):
    return schema["properties"]["nodes"]["items"]["properties"]["options"]["items"]


def big_spec(variables=30, factions=10, actions=20, states=5) -> WorldSpec:
    """A World Spec with `variables` + `factions` + `actions` + `states` names (the two built-in
    actions come on top of `actions`)."""
    return spec(
        states=[f"State{index}" for index in range(states)],
        variables=[{"key": f"var.v{index}", "type": "int", "default": 0} for index in range(variables)],
        factions=[f"faction{index}" for index in range(factions)],
        actions=[f"action{index}" for index in range(actions)],
    )


def enum_fields(schema) -> dict[str, bool]:
    """Whether each World Spec-backed field still has an enum."""
    option = option_schema(schema)["properties"]
    node = schema["properties"]["nodes"]["items"]["properties"]
    return {
        "variables": "enum" in option["conditions"]["items"]["properties"]["var"],
        "factions": "enum" in schema["properties"]["profile"]["properties"]["faction"],
        "actions": "enum" in option["effects"]["items"]["properties"]["action"],
        "states": "enum" in node["state_context"] and "enum" in option["effects"]["items"]["properties"]["state"],
    }


class GeminiSchemaTests(unittest.TestCase):
    def test_only_enforced_keywords_are_used_and_nesting_is_four_deep(self):
        schema = npc_response_schema(spec())

        used = {key for item in walk(schema) for key in item}
        self.assertEqual(used, {"type", "properties", "required", "items", "enum", "minItems"})
        serialized = json.dumps(schema)
        for ignored in ("minLength", "maxLength", "anyOf", "additionalProperties", "$ref", "uniqueItems"):
            self.assertNotIn(ignored, serialized)
        self.assertEqual(object_depth(schema), 4)

    def test_no_array_has_a_max_items_and_only_nodes_has_a_min_items(self):
        # gemini-3.5-flash-lite refuses a schema with even one maxItems (T0).
        for world in (spec(), spec(variables=[], factions=[], actions=[]), big_spec()):
            for baseline in (0, 5, DEFAULT_ENUM_BASELINE, 10_000):
                schema = npc_response_schema(world, enum_baseline=baseline)
                with self.subTest(baseline=baseline):
                    self.assertNotIn("maxItems", json.dumps(schema))
                    arrays = [item for item in walk(schema) if item.get("type") == "ARRAY"]
                    self.assertGreater(len(arrays), 1)
                    self.assertEqual([item for item in arrays if "minItems" in item], [schema["properties"]["nodes"]])
                    self.assertEqual(schema["properties"]["nodes"]["minItems"], 1)

    def test_world_spec_names_become_enums(self):
        schema = npc_response_schema(spec())
        node = schema["properties"]["nodes"]["items"]["properties"]
        condition = option_schema(schema)["properties"]["conditions"]["items"]["properties"]
        effect = option_schema(schema)["properties"]["effects"]["items"]["properties"]

        self.assertEqual(node["state_context"]["enum"], ["Idle", "Guarded", "Trusting"])
        self.assertEqual(effect["state"]["enum"], ["Idle", "Guarded", "Trusting"])
        self.assertEqual(condition["var"]["enum"], ["player.reputation", "quest.incinerator_key", "player.title"])
        self.assertEqual(
            effect["action"]["enum"], ["set_variable", "set_state", "give_item", "start_quest", "open_shop"]
        )
        self.assertEqual(schema["properties"]["profile"]["properties"]["faction"]["enum"], ["scavengers", "authority"])

    def test_server_owned_fields_are_not_asked_for(self):
        names = {name for item in walk(npc_response_schema(spec())) for name in item.get("properties", {})}

        self.assertEqual(names & {"schema_version", "npc_id", "loc_key", "ambient_lines", "initial_state"}, set())

    def test_empty_vocabularies_leave_no_empty_enum(self):
        schema = npc_response_schema(spec(variables=[], factions=[], actions=[]))

        self.assertNotIn("conditions", option_schema(schema)["properties"])
        effect = option_schema(schema)["properties"]["effects"]["items"]["properties"]
        self.assertEqual(effect["action"]["enum"], ["set_state"])
        self.assertNotIn("enum", schema["properties"]["profile"]["properties"]["faction"])
        self.assertTrue(all(item.get("enum", ["x"]) for item in walk(schema)))

    def test_the_generation_budget_is_public_and_must_fit_the_document_limits(self):
        self.assertEqual(
            (DEFAULT_BUDGET.nodes, DEFAULT_BUDGET.options, DEFAULT_BUDGET.conditions, DEFAULT_BUDGET.effects, DEFAULT_BUDGET.tags),
            (12, 4, 3, 4, 8),
        )
        self.assertEqual(GenerationBudget(nodes=3, options=2).nodes, 3)
        for limits in ({"nodes": 0}, {"nodes": 501}, {"options": 101}, {"conditions": 21}, {"effects": 21}, {"tags": 51}):
            with self.subTest(limits=limits), self.assertRaises(ValueError):
                GenerationBudget(**limits)

    def test_nothing_is_demoted_up_to_the_baseline(self):
        for world, total in ((spec(), 13), (big_spec(), 30 + 10 + 22 + 5)):
            with self.subTest(total=total):
                for baseline in (total, total + 1, 10_000):
                    build = build_npc_schema(world, enum_baseline=baseline)
                    self.assertEqual((build.demoted, build.allowed), ((), {}))
                    self.assertEqual(set(enum_fields(build.schema).values()), {True})

    def test_the_default_baseline_keeps_every_enum_of_a_maximum_world_spec(self):
        # T0 (2026-12-03): 50 states, 200 variables, 100 actions, 100 factions and the 2 built-in
        # actions (452 enum values in all) were accepted 6/6 with HTTP 200.
        world = big_spec(variables=200, factions=100, actions=100, states=50)
        build = build_npc_schema(world)

        self.assertGreaterEqual(DEFAULT_ENUM_BASELINE, 452)
        self.assertEqual((build.demoted, build.allowed), ((), {}))
        self.assertEqual(set(enum_fields(build.schema).values()), {True})
        self.assertEqual(len(npc_response_schema(world)["properties"]["profile"]["properties"]["faction"]["enum"]), 100)

    def test_enums_are_demoted_in_order_until_the_rest_fit(self):
        world = big_spec()  # variables 30, factions 10, actions 22, states 5: 67 in all
        expected = (
            (66, ("variables",)),  # one value too many: a whole vocabulary goes, not one value
            (37, ("variables",)),
            (36, ("variables", "factions")),  # 37 left after the variables
            (27, ("variables", "factions")),
            (26, ("variables", "factions", "actions")),
            (5, ("variables", "factions", "actions")),
            (4, ("variables", "factions", "actions", "states")),
            (0, ("variables", "factions", "actions", "states")),
        )
        self.assertEqual(DEMOTION_ORDER, ("variables", "factions", "actions", "states"))
        for baseline, demoted in expected:
            with self.subTest(baseline=baseline):
                build = build_npc_schema(world, enum_baseline=baseline)

                self.assertEqual(build.demoted, demoted)
                self.assertEqual(
                    enum_fields(build.schema), {name: name not in demoted for name in DEMOTION_ORDER}
                )

    def test_a_demoted_field_stays_a_string_and_its_allowed_values_are_returned(self):
        world = big_spec()
        build = build_npc_schema(world, enum_baseline=36)

        condition = option_schema(build.schema)["properties"]["conditions"]["items"]["properties"]
        self.assertEqual(condition["var"], {"type": "STRING"})
        self.assertEqual(build.allowed, {
            "variables": [f"var.v{index}" for index in range(30)],
            "factions": [f"faction{index}" for index in range(10)],
        })
        self.assertEqual(list(build.allowed), list(build.demoted))
        # What stays an enum keeps its values.
        node = build.schema["properties"]["nodes"]["items"]["properties"]
        self.assertEqual(node["state_context"]["enum"], [f"State{index}" for index in range(5)])
        # Without a demotion the schema is the same as the one npc_response_schema returns.
        self.assertEqual(npc_response_schema(world, enum_baseline=36), build.schema)

    def test_empty_vocabularies_are_never_reported_as_demoted(self):
        world = spec(variables=[], factions=[], actions=[])  # states 3 and the 1 built-in action

        self.assertEqual(choose_demotions({"variables": [], "factions": [], "actions": ["a"], "states": ["s"]}, 1), ("actions",))
        build = build_npc_schema(world, enum_baseline=0)
        self.assertEqual(build.demoted, ("actions", "states"))
        self.assertEqual(set(build.allowed), {"actions", "states"})
        with self.assertRaises(ValueError):
            build_npc_schema(world, enum_baseline=-1)

    def test_required_fields_cover_what_the_document_model_requires(self):
        schema = npc_response_schema(spec())
        node = schema["properties"]["nodes"]["items"]

        for model_name, item in (("Node", node), ("Option", option_schema(schema))):
            model = NpcDocument.model_json_schema()["$defs"][model_name]
            self.assertLessEqual(set(model.get("required", [])), set(item["required"]), model_name)

    def test_a_document_shaped_like_the_schema_passes_the_model(self):
        data = npc_data()
        written_by_model = {"profile": data["profile"], "root_node": data["root_node"], "nodes": data["nodes"]}

        document = NpcDocument.model_validate({"schema_version": "2.0", "npc_id": "x", **written_by_model})

        self.assertEqual(len(document.nodes), 3)

    def test_the_installed_sdk_accepts_the_schema(self):
        schema = npc_response_schema(spec())

        config = types.GenerateContentConfig(response_mime_type="application/json", response_schema=schema)
        parsed = types.Schema.model_validate(schema)

        self.assertEqual(config.response_mime_type, "application/json")
        self.assertIsNone(parsed.properties["nodes"].max_items)
        self.assertEqual(parsed.properties["nodes"].min_items, 1)


if __name__ == "__main__":
    unittest.main()
