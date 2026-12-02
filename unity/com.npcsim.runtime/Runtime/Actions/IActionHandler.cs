namespace NpcSim
{
    /// <summary>
    /// Runs one action that the runtime does not implement itself: give_item, start_quest and
    /// the project's own actions (WorldSpec.actions). set_state and set_variable are built in.
    /// Register a handler with <see cref="NpcController.RegisterActionHandler"/>, by putting a
    /// MonoBehaviour that implements it on the NPC's GameObject, or globally with
    /// <see cref="NpcActionRegistry.Register"/>.
    /// </summary>
    public interface IActionHandler
    {
        /// <summary>The effect's "action" value this handler runs, e.g. "give_item".</summary>
        string ActionId { get; }

        void Execute(ActionCall call, NpcController npc);
    }
}
