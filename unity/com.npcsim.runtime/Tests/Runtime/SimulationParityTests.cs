using System.Collections.Generic;
using System.Linq;
using NpcSim.Json;
using NUnit.Framework;
using UnityEngine;

namespace NpcSim.Tests
{
    /// <summary>
    /// Walks every choice sequence with NpcController and compares the nodes reached with
    /// validation.simulate (exported to simulation_expected.json), so the runtime opens exactly
    /// the options the server validator says are reachable.
    /// </summary>
    public sealed class SimulationParityTests
    {
        public static IEnumerable<TestCaseData> Scenarios()
        {
            var expected = (Dictionary<string, object>)MiniJson.Parse(Fixtures.Text("simulation_expected.json"));
            foreach (var pair in expected)
                foreach (Dictionary<string, object> scenario in (List<object>)pair.Value)
                    yield return new TestCaseData(pair.Key, scenario).SetName($"Parity_{pair.Key}_{scenario["scenario"]}");
        }

        [TestCaseSource(nameof(Scenarios))]
        public void RuntimeReachesTheSameNodesAsTheSimulator(string npcId, Dictionary<string, object> scenario)
        {
            var world = Fixtures.World();
            var definition = Fixtures.Npc(npcId);
            var overrides = ((Dictionary<string, object>)scenario["variables"]).ToDictionary(p => p.Key, p => (string)p.Value);
            var walk = new Walk(definition, world, overrides);
            try
            {
                long paths = walk.Explore(new List<int>());
                Assert.AreEqual(scenario["path_count"], paths, "path_count");
                CollectionAssert.AreEquivalent(Strings(scenario["visited_nodes"]), walk.Visited, "visited_nodes");
                CollectionAssert.AreEquivalent(Strings(scenario["ending_nodes"]), walk.Endings, "ending_nodes");
                CollectionAssert.AreEquivalent(Strings(scenario["stuck_nodes"]), walk.Stuck, "stuck_nodes");
            }
            finally
            {
                Object.DestroyImmediate(definition);
            }
        }

        private static List<string> Strings(object value) => ((List<object>)value).Cast<string>().ToList();

        private sealed class Walk
        {
            private readonly NpcDefinition definition;
            private readonly WorldSpecData world;
            private readonly Dictionary<string, string> overrides;
            public readonly HashSet<string> Visited = new HashSet<string>();
            public readonly HashSet<string> Endings = new HashSet<string>();
            public readonly HashSet<string> Stuck = new HashSet<string>();

            public Walk(NpcDefinition definition, WorldSpecData world, Dictionary<string, string> overrides)
            {
                this.definition = definition;
                this.world = world;
                this.overrides = overrides;
            }

            /// <summary>Number of complete paths below the node reached by <paramref name="choices"/>.</summary>
            public long Explore(List<int> choices)
            {
                DialogueView last = Replay(choices);
                if (last == null) return 0; // the root does not open
                Visited.Add(last.NodeId);
                if (last.IsFinal)
                {
                    (last.IsEnd ? Endings : Stuck).Add(last.NodeId);
                    return 1;
                }
                long total = 0;
                for (int i = 0; i < last.Options.Count; i++)
                    total += Explore(new List<int>(choices) { i });
                return total;
            }

            private DialogueView Replay(List<int> choices)
            {
                var gameObject = new GameObject("walk");
                try
                {
                    var npc = gameObject.AddComponent<NpcController>();
                    npc.definition = definition;
                    var store = new NpcVariableStore(world);
                    foreach (var pair in overrides) store.SetFromText(pair.Key, pair.Value);
                    npc.Variables = store;
                    DialogueView last = null;
                    npc.NodeEntered += view => last = view;
                    if (!npc.CanStartDialogue) return null;
                    npc.StartDialogue();
                    foreach (int choice in choices) npc.ChooseOption(choice);
                    return last;
                }
                finally
                {
                    Object.DestroyImmediate(gameObject);
                }
            }
        }
    }
}
