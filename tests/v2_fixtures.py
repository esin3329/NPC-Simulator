"""Sample v2 documents shared by the v2 tests. Each call returns a fresh copy."""


def world_spec_data() -> dict:
    return {
        "schema_version": "2.0",
        "project_id": "prj_incinerator",
        "states": ["Idle", "Guarded", "Trusting"],
        "variables": [
            {"key": "player.reputation", "type": "int", "default": 0},
            {"key": "quest.incinerator_key", "type": "bool", "default": False},
            {"key": "player.title", "type": "string", "default": ""},
        ],
        "factions": ["scavengers", "authority"],
        "actions": ["give_item", "start_quest", "open_shop"],
    }


def node(node_id: str, options=(), state: str = "Idle", **extra) -> dict:
    return {
        "id": node_id,
        "speaker": "npc",
        "state_context": state,
        "text": f"{node_id} 대사",
        "options": list(options),
        **extra,
    }


def option(option_id: str, target: str, conditions=(), effects=()) -> dict:
    return {
        "id": option_id,
        "text": f"{option_id} 선택지",
        "next_node_id": target,
        "conditions": list(conditions),
        "effects": list(effects),
    }


def npc_data() -> dict:
    """root -> (greet always) -> end, or (key quest done) -> trust, setting state Trusting."""
    return {
        "schema_version": "2.0",
        "npc_id": "guard_kim",
        "profile": {
            "system_name": "guard_kim",
            "display_name": "경비병 김",
            "personality_tags": ["신중함"],
            "faction": "authority",
        },
        "root_node": "root",
        "nodes": [
            node(
                "root",
                [
                    option("opt_greet", "bye"),
                    option(
                        "opt_key",
                        "trust",
                        conditions=[{"var": "quest.incinerator_key", "op": "==", "value": "true"}],
                        effects=[{"action": "set_state", "state": "Trusting"}],
                    ),
                ],
            ),
            node("bye", is_end=True),
            node("trust", state="Trusting", is_end=True),
        ],
    }
