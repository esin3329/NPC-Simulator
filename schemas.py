from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, model_validator


class _SchemaModel(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)


class WorldSetting(_SchemaModel):
    genre: str = Field(default="RPG", min_length=1, max_length=100)
    lore_summary: str = Field(default="Distopian Incinerator Zone", min_length=1, max_length=4000)


class GenerateNpcRequest(_SchemaModel):
    world_setting: WorldSetting = Field(default_factory=WorldSetting)
    user_prompt: str = Field(min_length=1, max_length=4000)
    max_dialogue_depth: int = Field(default=3, ge=1, le=8)
    client_api_key: str | None = Field(default=None, exclude=True, min_length=8, max_length=256)


class DialogueOption(_SchemaModel):
    option_text: str = Field(min_length=1, max_length=500)
    next_node_id: str = Field(min_length=1, max_length=128)
    required_conditions: dict[str, Any] = Field(default_factory=dict)


class DialogueNode(_SchemaModel):
    speaker: str = Field(min_length=1, max_length=100)
    state_context: str = Field(min_length=1, max_length=128)
    dialogue_text: str = Field(min_length=1, max_length=4000)
    options: list[DialogueOption] = Field(default_factory=list, max_length=100)


class NpcProfile(_SchemaModel):
    system_name: str = Field(min_length=1, max_length=128)
    display_name: str = Field(min_length=1, max_length=200)
    personality_tags: list[str] = Field(default_factory=list, max_length=50)
    faction: str = Field(min_length=1, max_length=200)
    base_states: list[str] = Field(min_length=1, max_length=50)


class DialogueSystem(_SchemaModel):
    root_node: str = Field(min_length=1, max_length=128)
    nodes: dict[str, DialogueNode] = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def validate_node_links(self) -> "DialogueSystem":
        if self.root_node not in self.nodes:
            raise ValueError("dialogue_system.root_node must reference an existing node id")

        for node_id, node in self.nodes.items():
            for index, option in enumerate(node.options):
                if option.next_node_id not in self.nodes:
                    raise ValueError(
                        f"dialogue_system.nodes.{node_id}.options.{index}.next_node_id references a missing node"
                    )
        return self


class AgentConversation(_SchemaModel):
    turn: int = Field(ge=1)
    player_action: str = Field(min_length=1, max_length=1000)
    npc_response: str = Field(min_length=1, max_length=2000)


class RuntimeSimulationSandbox(_SchemaModel):
    validation_status: str = Field(min_length=1, max_length=100)
    agent_conversations: list[AgentConversation] = Field(min_length=3, max_length=50)


class NpcBlueprint(_SchemaModel):
    model_config = ConfigDict(extra="allow", str_strip_whitespace=True)

    npc_profile: NpcProfile
    dialogue_system: DialogueSystem
    runtime_simulation_sandbox: RuntimeSimulationSandbox

    @model_validator(mode="after")
    def validate_semantics(self, info: ValidationInfo) -> "NpcBlueprint":
        states = self.npc_profile.base_states
        if len(set(states)) != len(states):
            raise ValueError("npc_profile.base_states must contain unique state names")

        for node_id, node in self.dialogue_system.nodes.items():
            if node.state_context not in states:
                raise ValueError(
                    f"dialogue_system.nodes.{node_id}.state_context must match a declared base state"
                )

        conversations = self.runtime_simulation_sandbox.agent_conversations
        if [turn.turn for turn in conversations] != list(range(1, len(conversations) + 1)):
            raise ValueError("runtime_simulation_sandbox turns must be sequential and start at 1")

        nodes = self.dialogue_system.nodes
        root = self.dialogue_system.root_node
        reachable = set()
        pending = [root]
        indegree = dict.fromkeys(nodes, 0)
        for node in nodes.values():
            for option in node.options:
                indegree[option.next_node_id] += 1

        while pending:
            node_id = pending.pop()
            if node_id in reachable:
                continue
            reachable.add(node_id)
            pending.extend(option.next_node_id for option in nodes[node_id].options)

        if reachable != nodes.keys():
            raise ValueError("dialogue_system.nodes must all be reachable from root_node")

        ready = [node_id for node_id, degree in indegree.items() if degree == 0]
        topological_order = []
        while ready:
            node_id = ready.pop()
            topological_order.append(node_id)
            for option in nodes[node_id].options:
                indegree[option.next_node_id] -= 1
                if indegree[option.next_node_id] == 0:
                    ready.append(option.next_node_id)

        if len(topological_order) != len(nodes):
            raise ValueError("dialogue_system.nodes must not contain cycles; use options=[] for an ending")

        max_depth = (info.context or {}).get("max_dialogue_depth")
        if max_depth is not None:
            depth_by_node = {root: 1}
            for node_id in topological_order:
                depth = depth_by_node.get(node_id)
                if depth is None:
                    continue
                if depth > max_depth:
                    raise ValueError(f"dialogue_system exceeds max_dialogue_depth ({max_depth})")
                for option in nodes[node_id].options:
                    depth_by_node[option.next_node_id] = max(
                        depth_by_node.get(option.next_node_id, 0),
                        depth + 1,
                    )
        return self



