namespace NpcSim
{
    /// <summary>One effect being run, with the node and option it came from.</summary>
    public sealed class ActionCall
    {
        public ActionCall(Effect effect, string nodeId, string optionId)
        {
            Effect = effect;
            NodeId = nodeId;
            OptionId = optionId;
        }

        public Effect Effect { get; }
        public string NodeId { get; }
        public string OptionId { get; }

        public string Action => Effect.action;
        /// <summary>Null when absent (for start_quest this is the quest id).</summary>
        public string Key => string.IsNullOrEmpty(Effect.key) ? null : Effect.key;
        /// <summary>Null when absent. "" is a real value.</summary>
        public string Value => Effect.Value;
        public string State => string.IsNullOrEmpty(Effect.state) ? null : Effect.state;
        /// <summary>Null when absent (give_item requires it).</summary>
        public string ItemId => string.IsNullOrEmpty(Effect.itemId) ? null : Effect.itemId;

        public override string ToString() => $"{Action} (node '{NodeId}', option '{OptionId}')";
    }
}
