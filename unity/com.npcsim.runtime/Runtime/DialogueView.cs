using System.Collections.Generic;

namespace NpcSim
{
    /// <summary>What a dialogue UI shows for the current node: its line and the options that are open.</summary>
    public sealed class DialogueView
    {
        internal DialogueView(DialogueNode node, List<OptionView> options)
        {
            Node = node;
            Options = options.AsReadOnly();
        }

        public DialogueNode Node { get; }
        public string NodeId => Node.id;
        public string Speaker => Node.speaker;
        public string Text => Node.text;
        /// <summary>Null when the document has no loc_key.</summary>
        public string LocKey => string.IsNullOrEmpty(Node.locKey) ? null : Node.locKey;
        public string StateContext => Node.stateContext;
        /// <summary>The node's is_end flag.</summary>
        public bool IsEnd => Node.isEnd;
        /// <summary>Open options, in document order. Pass an option's <see cref="OptionView.Index"/> to ChooseOption.</summary>
        public IReadOnlyList<OptionView> Options { get; }
        /// <summary>True when no option is open: the dialogue ends at this node.</summary>
        public bool IsFinal => Options.Count == 0;
    }

    public sealed class OptionView
    {
        internal OptionView(int index, DialogueOption option)
        {
            Index = index;
            Option = option;
        }

        public int Index { get; }
        public DialogueOption Option { get; }
        public string Id => Option.id;
        public string Text => Option.text;
        public string LocKey => string.IsNullOrEmpty(Option.locKey) ? null : Option.locKey;
        public string NextNodeId => Option.nextNodeId;
    }
}
