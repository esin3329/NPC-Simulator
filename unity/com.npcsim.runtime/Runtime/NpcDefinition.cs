using System;
using System.Collections.Generic;
using NpcSim.Json;
using UnityEngine;

namespace NpcSim
{
    /// <summary>
    /// One NPC (*.npc.json), imported by NpcJsonImporter. The importer also embeds the project's
    /// WorldSpec (the nearest *.npcworld.json in the same folder or a parent folder), so a
    /// definition carries the variable types and states it needs at runtime.
    /// </summary>
    public sealed class NpcDefinition : ScriptableObject
    {
        public string schemaVersion = NpcJson.SupportedSchemaVersion;
        public string npcId = "";
        public NpcProfile profile = new NpcProfile();
        public string rootNode = "";
        public List<DialogueNode> nodes = new List<DialogueNode>();
        public List<AmbientLine> ambientLines = new List<AmbientLine>();

        [Tooltip("Copy of the project's WorldSpec, taken at import. Empty when no *.npcworld.json was found.")]
        public WorldSpecData world = new WorldSpecData();

        [NonSerialized] private Dictionary<string, DialogueNode> nodeIndex;

        /// <summary>True when the importer found a WorldSpec for this NPC.</summary>
        public bool HasWorld => world != null && world.states != null && world.states.Count > 0;

        public DialogueNode FindNode(string id)
        {
            if (id == null) return null;
            if (nodeIndex == null || nodeIndex.Count != nodes.Count)
            {
                nodeIndex = new Dictionary<string, DialogueNode>(StringComparer.Ordinal);
                foreach (var node in nodes)
                    if (node != null && !nodeIndex.ContainsKey(node.id)) nodeIndex.Add(node.id, node);
            }
            return nodeIndex.TryGetValue(id, out DialogueNode found) ? found : null;
        }

        public DialogueNode RootNode => FindNode(rootNode);

        /// <summary>profile.initial_state, or the root node's state_context when it is absent.</summary>
        public string InitialState()
        {
            if (profile != null && !string.IsNullOrEmpty(profile.initialState)) return profile.initialState;
            return RootNode?.stateContext;
        }

        /// <summary>Call after editing <see cref="nodes"/> from code.</summary>
        public void InvalidateCache() => nodeIndex = null;

        private void OnValidate() => nodeIndex = null;

        /// <summary>Builds a definition from JSON at runtime (for loading documents outside the
        /// AssetDatabase). Throws NpcImportException on an invalid document.</summary>
        public static NpcDefinition FromJson(string npcJson, WorldSpecData world = null, List<string> warnings = null)
        {
            var definition = CreateInstance<NpcDefinition>();
            try
            {
                NpcJson.PopulateDefinition(npcJson, definition, warnings);
            }
            catch
            {
                DestroyImmediate(definition);
                throw;
            }
            definition.world = world ?? new WorldSpecData();
            definition.name = definition.npcId;
            if (warnings != null && world != null) warnings.AddRange(NpcDocumentChecks.FindReferenceProblems(definition, world));
            return definition;
        }
    }
}
