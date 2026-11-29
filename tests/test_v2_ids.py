import hashlib
import json
import os
import re
import subprocess
import sys
import unittest
from unittest.mock import patch

from pydantic import ValidationError

from npcdoc import ids
from npcdoc.models import ID_PATTERN, NpcDocument
from tests.v2_fixtures import node, npc_data, option


def raw_document(nodes, root) -> dict:
    return {**npc_data(), "root_node": root, "nodes": nodes}


class AssignIdTests(unittest.TestCase):
    def test_valid_ids_are_kept_unchanged(self):
        self.assertEqual(ids.assign_ids(npc_data()), npc_data())

    def test_invalid_ids_are_normalized_and_links_follow(self):
        data = raw_document(
            [
                node("시작", [option("첫 선택", "node-2"), option("b", "작별")]),
                node("node-2", is_end=True),
                node("작별", is_end=True),
            ],
            root="시작",
        )
        original = json.dumps(data, ensure_ascii=False)

        result = ids.assign_ids(data)

        node_ids = [item["id"] for item in result["nodes"]]
        for value in node_ids + [item["id"] for item in result["nodes"][0]["options"]]:
            self.assertRegex(value, ID_PATTERN)
        self.assertEqual(len(set(node_ids)), 3)
        self.assertEqual(result["root_node"], node_ids[0])
        self.assertEqual([item["next_node_id"] for item in result["nodes"][0]["options"]], node_ids[1:])
        self.assertEqual(json.dumps(data, ensure_ascii=False), original, "input must not be modified")
        NpcDocument.model_validate(result)

    def test_different_raw_ids_that_normalize_alike_stay_distinct(self):
        data = raw_document([node("a b", is_end=True), node("a-b", is_end=True), node("a_b", is_end=True)], "a_b")

        result = [item["id"] for item in ids.assign_ids(data)["nodes"]]

        self.assertEqual(len(set(result)), 3)
        self.assertEqual(result[2], "a_b")

    def test_duplicate_raw_ids_remain_duplicates_for_the_model_to_reject(self):
        for duplicate in ("same", "같음"):
            with self.subTest(duplicate=duplicate):
                data = raw_document([node(duplicate, is_end=True), node(duplicate, is_end=True)], duplicate)
                with self.assertRaisesRegex(ValidationError, "duplicate node id"):
                    NpcDocument.model_validate(ids.assign_ids(data))

    def test_missing_ids_are_assigned_without_capturing_broken_links(self):
        data = raw_document(
            [
                node("root", [option("", "node_2"), option("opt_1", "root")]),
                {"speaker": "npc", "state_context": "Idle", "text": "id 없음", "is_end": True},
            ],
            "root",
        )

        result = ids.assign_ids(data)

        self.assertEqual(result["nodes"][1]["id"], "node_3", "node_2 is already referenced")
        self.assertEqual(result["nodes"][0]["options"][0]["next_node_id"], "node_2")
        option_ids = [item["id"] for item in result["nodes"][0]["options"]]
        self.assertEqual(option_ids, ["opt_2", "opt_1"])

    def test_normalizing_a_broken_link_does_not_connect_it(self):
        target = ids.normalize_id("없는 곳", "node")
        data = raw_document([node("root", [option("a", "없는 곳")]), node(target, is_end=True)], "root")

        result = ids.assign_ids(data)

        self.assertNotIn(result["nodes"][0]["options"][0]["next_node_id"], {"root", target})

    def test_long_ids_are_cut_but_stay_distinct(self):
        first, second = (ids.normalize_id("x" * 200 + tail, "node") for tail in "ab")

        self.assertEqual((len(first), len(second)), (128, 128))
        self.assertNotEqual(first, second)

    def test_malformed_shapes_are_left_for_the_model(self):
        for data in ({}, {"nodes": "no"}, {"nodes": [1, None]}, {"nodes": [{"options": "no"}]}):
            with self.subTest(data=data):
                with self.assertRaises(ValidationError):
                    NpcDocument.model_validate(ids.assign_ids(data))


class LocKeyTests(unittest.TestCase):
    def test_loc_keys_come_from_ids_and_are_unique(self):
        data = npc_data()
        # A node called "ambient" with option "line" must not collide with an ambient line.
        data["nodes"].append(node("ambient", [option("line", "bye")]))
        data["ambient_lines"] = [{"id": "line", "text": "혼잣말"}]
        document = NpcDocument.model_validate(data)

        result = ids.assign_loc_keys(document)

        self.assertEqual(result.nodes[0].loc_key, "npc.guard_kim.root")
        self.assertEqual(result.nodes[0].options[0].loc_key, "npc.guard_kim.root.opt_greet")
        self.assertEqual(result.ambient_lines[0].loc_key, "bark.guard_kim.line")
        keys = [item.loc_key for item in result.nodes]
        keys += [choice.loc_key for item in result.nodes for choice in item.options]
        keys += [line.loc_key for line in result.ambient_lines]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertIsNone(document.nodes[0].loc_key, "input must not be modified")
        self.assertEqual(ids.assign_loc_keys(result), result)

    def test_existing_keys_are_never_changed_and_only_empty_ones_are_filled(self):
        data = npc_data()
        data["nodes"][0]["loc_key"] = "translators.greeting"
        data["nodes"][0]["options"][0]["loc_key"] = "npc.other_npc.old"
        data["nodes"][1]["loc_key"] = "npc.guard_kim.bye"
        document = NpcDocument.model_validate(data)

        result = ids.assign_loc_keys(document)

        self.assertEqual(result.nodes[0].loc_key, "translators.greeting")
        self.assertEqual(result.nodes[0].options[0].loc_key, "npc.other_npc.old")
        self.assertEqual(result.nodes[1].loc_key, "npc.guard_kim.bye")
        self.assertEqual(result.nodes[0].options[1].loc_key, "npc.guard_kim.root.opt_key")
        self.assertEqual(ids.assign_loc_keys(result), result)

    def test_a_new_key_that_is_taken_gets_a_suffix_and_old_duplicates_stay(self):
        data = npc_data()
        # Someone gave these lines the keys that other lines would get.
        data["nodes"][2]["loc_key"] = "npc.guard_kim.root"
        data["nodes"][1]["loc_key"] = "npc.guard_kim.root_2"
        data["nodes"][0]["options"][0]["loc_key"] = "shared.line"
        data["nodes"][0]["options"][1]["loc_key"] = "shared.line"

        result = ids.assign_loc_keys(NpcDocument.model_validate(data))

        self.assertEqual(result.nodes[0].loc_key, "npc.guard_kim.root_3")
        self.assertEqual([item.loc_key for item in result.nodes[0].options], ["shared.line"] * 2)

    def test_longest_ids_fit_the_model_limit(self):
        longest = "a" * 128
        data = raw_document([node(longest, [option(longest, longest)])], longest)
        data["npc_id"] = "a" * 64

        result = ids.assign_loc_keys(NpcDocument.model_validate(data))

        NpcDocument.model_validate(result.model_dump())


class CSharpNameTests(unittest.TestCase):
    IDENTIFIER = r"^[A-Z_][A-Za-z0-9_]*$"

    def test_pascal_case(self):
        self.assertEqual(
            ids.csharp_identifiers(["player.reputation", "quest.incinerator_key", "guard kim", "NPC"]),
            {"NPC": "NPC", "guard kim": "GuardKim", "player.reputation": "PlayerReputation",
             "quest.incinerator_key": "QuestIncineratorKey"},
        )

    def test_keywords_digits_korean_and_symbols_give_legal_identifiers(self):
        names = ["class", "int", "namespace", "3rd_guard", "경비병", "경비대장", "guard 경비", "---", "", "__x"]

        result = ids.csharp_identifiers(names)

        for name, identifier in result.items():
            with self.subTest(name=name):
                self.assertRegex(identifier, self.IDENTIFIER)
                self.assertLessEqual(len(identifier), 128)
        self.assertEqual(result["class"], "Class")
        self.assertEqual(result["3rd_guard"], "_3rdGuard")
        self.assertEqual(len(set(result.values())), len(names))

    def test_collisions_and_reserved_names_do_not_depend_on_order(self):
        names = ["player.gold", "player_gold", "PlayerGold", "ToString", "NpcSimIds", "x" * 200, "x" * 201]

        forward = ids.csharp_identifiers(names, reserved={"NpcSimIds"})
        backward = ids.csharp_identifiers(reversed(names), reserved={"NpcSimIds"})

        self.assertEqual(forward, backward)
        self.assertEqual(len(set(forward.values())), len(names))
        self.assertNotIn("ToString", forward.values())
        self.assertNotIn("NpcSimIds", forward.values())
        for identifier in forward.values():
            self.assertRegex(identifier, self.IDENTIFIER)
            self.assertLessEqual(len(identifier), 128)


class DigitLeadingIdTests(unittest.TestCase):
    """design-v2 1.3.1: ids may start with a digit; C# and Yarn names add a prefix."""

    def test_digit_leading_ids_are_valid_and_prefixed_in_generated_names(self):
        data = raw_document([node("1st", [option("2", "3_end")]), node("3_end", is_end=True)], "1st")
        data["npc_id"] = "7guard"

        assigned = ids.assign_ids(data)
        document = ids.assign_loc_keys(NpcDocument.model_validate(assigned))

        self.assertEqual(assigned, data, "valid ids are not rewritten")
        self.assertEqual(document.nodes[0].loc_key, "npc.7guard.1st")
        self.assertEqual(
            ids.csharp_identifiers(["1st", "2", "3_end", "7guard"]),
            {"1st": "_1st", "2": "_2", "3_end": "_3End", "7guard": "_7guard"},
        )
        titles = ids.yarn_node_titles([("7guard", "1st"), ("7guard", "3_end")])
        self.assertEqual(titles[("7guard", "1st")], "npc_7guard_1st")
        for title in titles.values():
            self.assertRegex(title, r"^[A-Za-z_][A-Za-z0-9_]*$")


class FileNameRuleTests(unittest.TestCase):
    def test_shortened_ids_keep_the_start_and_a_hash_of_the_whole(self):
        long_id = "a" * 70

        short = ids.shorten_id(long_id, 64)

        self.assertEqual(short, "a" * 55 + "_" + hashlib.sha256(long_id.encode()).hexdigest()[:8])
        self.assertNotEqual(short, ids.shorten_id("a" * 71, 64))
        self.assertEqual(ids.shorten_id("a" * 64, 64), "a" * 64)

    def test_windows_reserved_names(self):
        for name in ("con", "PRN", "Aux", "nul", "com1", "lpt9"):
            self.assertTrue(ids.is_windows_reserved(name), name)
        for name in ("com0", "com10", "lpt", "console", "con_1", "a_con"):
            self.assertFalse(ids.is_windows_reserved(name), name)


class YarnNameTests(unittest.TestCase):
    def test_titles_are_unique_across_npcs(self):
        keys = [("guard", "root"), ("merchant", "root"), ("a_b", "c"), ("a", "b_c")]

        titles = ids.yarn_node_titles(keys)

        self.assertEqual(titles[("guard", "root")], "npc_guard_root")
        self.assertEqual(len(set(titles.values())), 4)
        self.assertTrue(all(re.fullmatch(r"[A-Za-z0-9_]+", title) for title in titles.values()))
        self.assertEqual(titles, ids.yarn_node_titles(reversed(keys)))

    def test_hashed_line_tags_are_the_sha256_prefix_and_keep_similar_keys_apart(self):
        keys = ["npc.a_b.c", "npc.a.b_c", "bark.guard.line"]

        tags = ids.hashed_yarn_line_tags(keys)

        for key in keys:
            self.assertEqual(tags[key], "#line:" + hashlib.sha256(key.encode()).hexdigest()[:12])
        self.assertEqual(len(set(tags.values())), 3)
        self.assertEqual(tags, ids.hashed_yarn_line_tags(reversed(keys + keys)))
        with self.assertRaises(ValueError):
            ids.hashed_yarn_line_tags(["has space"])

    def test_a_hash_collision_is_an_error_not_a_shared_tag(self):
        with patch.object(ids, "_HASHED_LINE_TAG_LENGTH", 0):
            with self.assertRaisesRegex(ValueError, "share the tag"):
                ids.hashed_yarn_line_tags(["npc.a.b", "npc.a.c"])

    def test_line_tag(self):
        self.assertEqual(ids.yarn_line_tag("npc.guard.root"), "#line:npc.guard.root")
        for bad in ("has space", "a#b", "", "a..b"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    ids.yarn_line_tag(bad)


class DeterminismTests(unittest.TestCase):
    def test_hash_suffixes_come_from_sha256_in_every_process(self):
        script = (
            "import json; from npcdoc import ids;"
            "print(json.dumps([ids.csharp_base_identifier('\\uacbd\\ube44\\ubcd1'),"
            "ids.hashed_yarn_line_tags(['npc.guard.root'])]))"
        )
        outputs = [
            json.loads(
                subprocess.run(
                    [sys.executable, "-c", script],
                    capture_output=True,
                    text=True,
                    check=True,
                    env={**os.environ, "PYTHONHASHSEED": seed},
                ).stdout
            )
            for seed in ("1", "999")
        ]

        suffix = hashlib.sha256("경비병".encode()).hexdigest()[:8]
        tag = "#line:" + hashlib.sha256(b"npc.guard.root").hexdigest()[:12]
        self.assertEqual(outputs, [[f"Id_{suffix}", {"npc.guard.root": tag}]] * 2)

    def test_output_is_identical_in_processes_with_different_hash_seeds(self):
        script = (
            "import json; from npcdoc import ids;"
            "names=['경비병','a b','a-b','player.gold','player_gold'];"
            "data={'root_node':'시작','nodes':[{'id':'시작','options':[{'next_node_id':'끝 1'}]},{'id':'끝 1'},{}]};"
            "print(json.dumps([ids.assign_ids(data), ids.csharp_identifiers(set(names))], ensure_ascii=True))"
        )
        outputs = {
            subprocess.run(
                [sys.executable, "-c", script],
                capture_output=True,
                text=True,
                check=True,
                env={**os.environ, "PYTHONHASHSEED": seed},
            ).stdout
            for seed in ("1", "2", "3")
        }

        self.assertEqual(len(outputs), 1)


if __name__ == "__main__":
    unittest.main()
