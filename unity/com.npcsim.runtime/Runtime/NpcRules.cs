using System.Collections.Generic;

namespace NpcSim
{
    /// <summary>
    /// The dialogue rules the server validator uses (validation/rules.py, validation/simulate.py),
    /// so that what the validator reports as reachable is what the game shows.
    /// </summary>
    public static class NpcRules
    {
        /// <summary>
        /// The NPC state after choosing <paramref name="option"/> at <paramref name="node"/>: the
        /// last set_state wins; without one the state stays the node's state_context
        /// (rules.state_after).
        /// </summary>
        public static string StateAfter(DialogueNode node, DialogueOption option)
        {
            string state = node.stateContext;
            foreach (var effect in option.effects)
                if (effect.action == NpcBuiltinActions.SetState && !string.IsNullOrEmpty(effect.state))
                    state = effect.state;
            return state;
        }

        /// <summary>
        /// An option opens when its target node exists, every condition holds, and the state
        /// after its effects is the target's state_context (simulate.children).
        /// </summary>
        public static bool IsOptionOpen(
            NpcDefinition definition, DialogueNode node, DialogueOption option,
            INpcVariables variables, IConditionEvaluator evaluator)
        {
            var target = definition.FindNode(option.nextNodeId);
            if (target == null) return false;
            foreach (var condition in option.conditions)
                if (!evaluator.Evaluate(condition, variables)) return false;
            return StateAfter(node, option) == target.stateContext;
        }
    }

    /// <summary>References into the WorldSpec that it does not declare (models.find_reference_problems).</summary>
    public static class NpcDocumentChecks
    {
        private static readonly string[] OrderingOperators = { ">", ">=", "<", "<=" };

        public static List<string> FindReferenceProblems(NpcDefinition definition, WorldSpecData world)
        {
            var problems = new List<string>();
            if (definition == null || world == null) return problems;
            if (world.factions.Count > 0 && !world.factions.Contains(definition.profile.faction))
                problems.Add($"profile.faction: undeclared faction '{definition.profile.faction}'");
            string initial = definition.profile.initialState;
            if (!string.IsNullOrEmpty(initial) && !world.states.Contains(initial))
                problems.Add($"profile.initial_state: undeclared state '{initial}'");
            if (definition.RootNode == null)
                problems.Add($"root_node: node '{definition.rootNode}' does not exist");

            foreach (var node in definition.nodes)
            {
                if (!world.states.Contains(node.stateContext))
                    problems.Add($"nodes.{node.id}.state_context: undeclared state '{node.stateContext}'");
                foreach (var option in node.options)
                {
                    string location = $"nodes.{node.id}.options.{option.id}";
                    if (definition.FindNode(option.nextNodeId) == null)
                        problems.Add($"{location}: next node '{option.nextNodeId}' does not exist");
                    for (int i = 0; i < option.conditions.Count; i++)
                        CheckCondition(option.conditions[i], world, $"{location}.conditions.{i}", problems);
                    for (int i = 0; i < option.effects.Count; i++)
                        CheckEffect(option.effects[i], world, $"{location}.effects.{i}", problems);
                }
            }
            return problems;
        }

        private static void CheckCondition(Condition condition, WorldSpecData world, string location, List<string> problems)
        {
            var variable = world.FindVariable(condition.var);
            if (variable == null)
            {
                problems.Add($"{location}: undeclared variable '{condition.var}'");
                return;
            }
            bool numeric = variable.type == NpcVariableType.Int || variable.type == NpcVariableType.Float;
            if (System.Array.IndexOf(OrderingOperators, condition.op) >= 0 && !numeric)
                problems.Add($"{location}: operator '{condition.op}' needs a numeric variable, but '{variable.key}' is {NpcValues.TypeName(variable.type)}");
            if (!NpcValues.TryParse(condition.value, variable.type, out _))
                problems.Add($"{location}: '{condition.value}' is not a valid {NpcValues.TypeName(variable.type)} value for variable '{variable.key}'");
        }

        private static void CheckEffect(Effect effect, WorldSpecData world, string location, List<string> problems)
        {
            if (!world.AllowsAction(effect.action))
            {
                problems.Add($"{location}: undeclared action '{effect.action}'");
                return;
            }
            switch (effect.action)
            {
                case NpcBuiltinActions.SetState:
                    if (string.IsNullOrEmpty(effect.state)) problems.Add($"{location}: action 'set_state' is missing state");
                    else if (!world.states.Contains(effect.state)) problems.Add($"{location}: undeclared state '{effect.state}'");
                    break;
                case NpcBuiltinActions.SetVariable:
                    if (string.IsNullOrEmpty(effect.key) || !effect.hasValue)
                    {
                        problems.Add($"{location}: action 'set_variable' is missing key or value");
                        break;
                    }
                    var variable = world.FindVariable(effect.key);
                    if (variable == null) problems.Add($"{location}: undeclared variable '{effect.key}'");
                    else if (!NpcValues.TryParse(effect.value, variable.type, out _))
                        problems.Add($"{location}: '{effect.value}' is not a valid {NpcValues.TypeName(variable.type)} value for variable '{variable.key}'");
                    break;
                case "give_item":
                    if (string.IsNullOrEmpty(effect.itemId)) problems.Add($"{location}: action 'give_item' is missing item_id");
                    break;
                case "start_quest":
                    if (string.IsNullOrEmpty(effect.key)) problems.Add($"{location}: action 'start_quest' is missing key");
                    break;
            }
        }
    }
}
