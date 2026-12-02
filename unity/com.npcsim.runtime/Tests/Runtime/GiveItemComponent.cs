using UnityEngine;

namespace NpcSim.Tests
{
    /// <summary>An action handler living on the NPC's GameObject.</summary>
    public sealed class GiveItemComponent : MonoBehaviour, IActionHandler
    {
        public int Count;
        public string ActionId => "give_item";
        public void Execute(ActionCall call, NpcController npc) => Count++;
    }
}
