using System;
using System.Collections.Generic;
using UnityEngine;

namespace NpcSim
{
    /// <summary>
    /// Runs one NPC's dialogue. The package has no UI: listen to <see cref="NodeEntered"/>,
    /// show <see cref="DialogueView.Options"/>, and call <see cref="ChooseOption"/>.
    /// </summary>
    [AddComponentMenu("NPC Simulator/NPC Controller")]
    public sealed class NpcController : MonoBehaviour
    {
        public NpcDefinition definition;

        private string state;
        private NpcDefinition stateDefinition;
        private INpcVariables variables;
        private readonly Dictionary<string, IActionHandler> handlers = new Dictionary<string, IActionHandler>(StringComparer.Ordinal);
        private readonly List<IActionHandler> componentHandlers = new List<IActionHandler>();

        public event Action<DialogueView> NodeEntered;
        /// <summary>from, to.</summary>
        public event Action<string, string> StateChanged;
        public event Action DialogueEnded;

        /// <summary>The NPC's state: profile.initial_state (or the root's state_context) until something changes it.</summary>
        public string CurrentState
        {
            get
            {
                EnsureState();
                return state;
            }
        }

        /// <summary>The node being shown, or null outside a dialogue.</summary>
        public DialogueView CurrentNode { get; private set; }

        public bool IsInDialogue => CurrentNode != null;

        /// <summary>
        /// Variables for conditions and set_variable. Defaults to the store shared by every NPC
        /// of the same project (<see cref="NpcVariableStore.Shared"/>). Assign your own to use save data.
        /// </summary>
        public INpcVariables Variables
        {
            get
            {
                if (variables == null)
                    variables = definition != null ? NpcVariableStore.Shared(definition.world) : new NpcVariableStore();
                return variables;
            }
            set => variables = value;
        }

        public IConditionEvaluator ConditionEvaluator { get; set; } = DefaultConditionEvaluator.Instance;

        /// <summary>True when the root node opens in the current state.</summary>
        public bool CanStartDialogue =>
            definition != null && definition.RootNode != null && definition.RootNode.stateContext == CurrentState;

        public void RegisterActionHandler(IActionHandler handler)
        {
            if (handler == null) throw new ArgumentNullException(nameof(handler));
            NpcActionRegistry.CheckActionId(handler);
            handlers[handler.ActionId] = handler;
        }

        public void UnregisterActionHandler(IActionHandler handler)
        {
            if (handler != null && handlers.TryGetValue(handler.ActionId ?? "", out var current) && current == handler)
                handlers.Remove(handler.ActionId);
        }

        public void StartDialogue()
        {
            if (definition == null) throw new InvalidOperationException("NpcController has no definition");
            if (IsInDialogue)
            {
                Debug.LogWarning($"[NpcSim] {name}: StartDialogue called during a dialogue; ignored", this);
                return;
            }
            var root = definition.RootNode;
            if (root == null)
            {
                Debug.LogError($"[NpcSim] {definition.name}: root node '{definition.rootNode}' does not exist", this);
                return;
            }
            if (root.stateContext != CurrentState)
            {
                Debug.LogWarning($"[NpcSim] {definition.name}: the NPC is in '{CurrentState}' but the root node opens only in '{root.stateContext}'", this);
                return;
            }
            EnterNode(root);
        }

        /// <summary>Chooses <c>CurrentNode.Options[index]</c>: runs its effects in order, then enters the next node.</summary>
        public void ChooseOption(int index)
        {
            var view = CurrentNode;
            if (view == null) throw new InvalidOperationException("no dialogue is running");
            if (index < 0 || index >= view.Options.Count) throw new ArgumentOutOfRangeException(nameof(index));
            var node = view.Node;
            var option = view.Options[index].Option;

            foreach (var effect in option.effects) RunEffect(effect, node, option);
            if (CurrentNode != view) return; // an action handler ended or restarted the dialogue

            var target = definition.FindNode(option.nextNodeId);
            if (target == null || target.stateContext != CurrentState)
            {
                Debug.LogWarning($"[NpcSim] {definition.name}: after option '{option.id}' the NPC is in '{CurrentState}', but node '{option.nextNodeId}' does not open in it; the dialogue ends", this);
                EndDialogue();
                return;
            }
            EnterNode(target);
        }

        public void SetState(string newState)
        {
            if (string.IsNullOrEmpty(newState)) throw new ArgumentException("state is empty", nameof(newState));
            if (definition != null && definition.HasWorld && !definition.world.states.Contains(newState))
                throw new ArgumentException($"state '{newState}' is not declared in the WorldSpec", nameof(newState));
            SetStateCore(newState);
        }

        /// <summary>Puts the NPC back to its initial state.</summary>
        public void ResetState()
        {
            stateDefinition = null;
            EnsureState();
        }

        public void EndDialogue()
        {
            if (CurrentNode == null) return;
            CurrentNode = null;
            DialogueEnded?.Invoke();
        }

        private void EnsureState()
        {
            if (stateDefinition == definition && state != null) return;
            stateDefinition = definition;
            state = definition != null ? definition.InitialState() : null;
        }

        private void SetStateCore(string newState)
        {
            string old = CurrentState;
            if (old == newState) return;
            state = newState;
            StateChanged?.Invoke(old, newState);
        }

        private void EnterNode(DialogueNode node)
        {
            var open = new List<OptionView>();
            foreach (var option in node.options)
                if (NpcRules.IsOptionOpen(definition, node, option, Variables, ConditionEvaluator))
                    open.Add(new OptionView(open.Count, option));
            var view = new DialogueView(node, open);
            CurrentNode = view;
            NodeEntered?.Invoke(view);
            if (CurrentNode != view || !view.IsFinal) return;
            if (!node.isEnd)
                Debug.LogWarning($"[NpcSim] {definition.name}: no option of node '{node.id}' is open and it is not is_end; the dialogue ends", this);
            EndDialogue();
        }

        private void RunEffect(Effect effect, DialogueNode node, DialogueOption option)
        {
            switch (effect.action)
            {
                case NpcBuiltinActions.SetState:
                    if (!string.IsNullOrEmpty(effect.state)) SetStateCore(effect.state);
                    return;
                case NpcBuiltinActions.SetVariable:
                    try
                    {
                        Variables.SetFromText(effect.key, effect.Value);
                    }
                    catch (ArgumentException exc)
                    {
                        Debug.LogWarning($"[NpcSim] {definition.name}: set_variable in option '{option.id}' skipped: {exc.Message}", this);
                    }
                    return;
            }
            var handler = FindHandler(effect.action);
            if (handler == null)
            {
                Debug.LogWarning($"[NpcSim] {definition.name}: no IActionHandler for action '{effect.action}' (option '{option.id}')", this);
                return;
            }
            try
            {
                handler.Execute(new ActionCall(effect, node.id, option.id), this);
            }
            catch (Exception exc)
            {
                Debug.LogException(exc, this);
            }
        }

        private IActionHandler FindHandler(string action)
        {
            if (handlers.TryGetValue(action ?? "", out var handler)) return handler;
            componentHandlers.Clear();
            GetComponents(componentHandlers);
            foreach (var candidate in componentHandlers)
                if (candidate.ActionId == action) return candidate;
            return NpcActionRegistry.TryGet(action, out handler) ? handler : null;
        }
    }
}
