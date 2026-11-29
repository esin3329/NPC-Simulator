"""Export the v2 test documents to JSON for the Unity runtime tests.

Writes unity/com.npcsim.runtime/Tests/Runtime/Fixtures/. The documents come from
tests/v2_fixtures.py (the Python tests' own samples) plus a few variants built with its
helpers. Every valid document is checked with npcdoc.models, and validation.simulate is run
on it so the C# tests can check that the runtime reaches the same nodes as the server.

Run from the repository root:
    uv run --no-project --with pydantic==2.14.4 python unity/export_test_fixtures.py
(or `python unity/export_test_fixtures.py` in an environment with requirements.txt installed)

The files use a plain .json extension (not .npc.json) so that the broken documents in the
set do not log import errors in projects that install the package.
"""

import copy
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from npcdoc.models import NpcDocument, WorldSpec, parse_npc_document  # noqa: E402
from tests.v2_fixtures import node, npc_data, option, world_spec_data  # noqa: E402
from validation.simulate import simulate  # noqa: E402

PACKAGE = REPO / "unity" / "com.npcsim.runtime"
OUT = PACKAGE / "Tests" / "Runtime" / "Fixtures"
SAMPLE = PACKAGE / "Samples~" / "BasicDialogue" / "Data"


def variable_effects() -> dict:
    """set_variable effects feeding later conditions, plus a delegated give_item."""
    document = npc_data()
    document["npc_id"] = "merchant_park"
    document["profile"].update(system_name="merchant_park", display_name="상인 박", faction="scavengers")
    document["nodes"] = [
        node(
            "root",
            [
                option(
                    "opt_help",
                    "check",
                    effects=[
                        {"action": "set_variable", "key": "player.reputation", "value": "10"},
                        {"action": "set_variable", "key": "player.title", "value": "친구"},
                        {"action": "give_item", "item_id": "incinerator_key"},
                    ],
                ),
                option("opt_ignore", "check"),
            ],
        ),
        node(
            "check",
            [
                option("opt_high", "thanks", conditions=[{"var": "player.reputation", "op": ">=", "value": "10"}]),
                option("opt_low", "shrug", conditions=[{"var": "player.reputation", "op": "<", "value": "10"}]),
                option("opt_titled", "thanks", conditions=[{"var": "player.title", "op": "==", "value": "친구"}]),
            ],
        ),
        node("thanks", is_end=True),
        node("shrug", is_end=True),
    ]
    return document


def state_rules() -> dict:
    """An option whose state after its effects does not match the target stays closed."""
    document = npc_data()
    document["npc_id"] = "warden_lee"
    document["profile"].update(system_name="warden_lee", display_name="간수 이")
    document["nodes"] = [
        node(
            "root",
            [
                option("opt_no_state", "guarded"),
                option("opt_set_state", "guarded", effects=[{"action": "set_state", "state": "Guarded"}]),
            ],
        ),
        node("guarded", state="Guarded", is_end=True),
    ]
    return document


def root_never_opens() -> dict:
    document = npc_data()
    document["npc_id"] = "sleeper_choi"
    document["profile"].update(system_name="sleeper_choi", display_name="잠꾸러기 최", initial_state="Guarded")
    return document


def unsupported_version(data: dict) -> dict:
    data = copy.deepcopy(data)
    data["schema_version"] = "1.0"
    return data


# Variable overrides per document; each becomes one simulate() scenario.
SCENARIOS = {
    "guard_kim": {"default": {}, "has_key": {"quest.incinerator_key": "true"}},
    "merchant_park": {"default": {}, "respected": {"player.reputation": "10"}},
    "warden_lee": {"default": {}},
    "sleeper_choi": {"default": {}},
}


def write(name: str, data: dict, folder: Path = OUT) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    (folder / name).write_text(text, encoding="utf-8", newline="\n")


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    world_data = world_spec_data()
    world = WorldSpec.model_validate(world_data)
    write("world_spec.json", world_data)

    npcs = [npc_data(), variable_effects(), state_rules(), root_never_opens()]
    expected = {}
    for data in npcs:
        document: NpcDocument = parse_npc_document(data, world)
        write(f"{document.npc_id}.json", data)
        expected[document.npc_id] = [
            {
                "scenario": scenario,
                "variables": overrides,
                **{
                    key: result.get(key)
                    for key in ("status", "reason", "path_count", "visited_nodes", "ending_nodes", "stuck_nodes")
                    if key in result
                },
            }
            for scenario, overrides in SCENARIOS[document.npc_id].items()
            for result in [simulate(document, world, overrides, name=scenario)]
        ]
    write("simulation_expected.json", expected)

    write("unsupported_version.json", unsupported_version(npc_data()))
    write("world_unsupported_version.json", unsupported_version(world_data))
    print(f"wrote {len(list(OUT.glob('*.json')))} files to {OUT.relative_to(REPO)}")

    # The sample uses the same documents under the extensions the importer handles.
    (SAMPLE / "Npcs").mkdir(parents=True, exist_ok=True)
    write("WorldSpec.npcworld.json", world_data, SAMPLE)
    write("guard_kim.npc.json", npcs[0], SAMPLE / "Npcs")
    write("merchant_park.npc.json", npcs[1], SAMPLE / "Npcs")
    print(f"updated the sample data in {SAMPLE.relative_to(REPO)}")


if __name__ == "__main__":
    main()
