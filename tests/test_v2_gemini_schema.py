import json
import unittest

from google.genai import types

from npcdoc.gemini_schema import npc_response_schema, object_depth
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


class GeminiSchemaTests(unittest.TestCase):
    def test_only_enforced_keywords_are_used_and_nesting_is_four_deep(self):
        schema = npc_response_schema(spec())

        used = {key for item in walk(schema) for key in item}
        self.assertEqual(used, {"type", "properties", "required", "items", "enum", "maxItems", "minItems"})
        serialized = json.dumps(schema)
        for ignored in ("minLength", "maxLength", "anyOf", "additionalProperties", "$ref", "uniqueItems"):
            self.assertNotIn(ignored, serialized)
        self.assertEqual(object_depth(schema), 4)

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

    def test_limits_become_max_items_and_must_fit_the_model(self):
        schema = npc_response_schema(spec(), max_nodes=3, max_options=2)

        self.assertEqual((schema["properties"]["nodes"]["maxItems"], schema["properties"]["nodes"]["minItems"]), (3, 1))
        self.assertEqual(schema["properties"]["nodes"]["items"]["properties"]["options"]["maxItems"], 2)
        for limits in ({"max_nodes": 0}, {"max_nodes": 501}, {"max_options": 101}, {"max_effects": 21}):
            with self.subTest(limits=limits), self.assertRaises(ValueError):
                npc_response_schema(spec(), **limits)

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
        self.assertEqual(parsed.properties["nodes"].max_items, 12)


if __name__ == "__main__":
    unittest.main()
