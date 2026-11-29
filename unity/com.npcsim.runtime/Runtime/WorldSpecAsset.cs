using System.Collections.Generic;
using NpcSim.Json;
using UnityEngine;

namespace NpcSim
{
    /// <summary>The project-wide WorldSpec (*.npcworld.json), imported by NpcJsonImporter.</summary>
    public sealed class WorldSpecAsset : ScriptableObject
    {
        public WorldSpecData data = new WorldSpecData();

        public string ProjectId => data.projectId;
        public IReadOnlyList<string> States => data.states;
        public IReadOnlyList<VariableDeclaration> Variables => data.variables;
        public IReadOnlyList<string> Factions => data.factions;
        public IReadOnlyList<string> Actions => data.actions;

        /// <summary>The variable store NpcControllers of this project share by default.</summary>
        public NpcVariableStore SharedVariables => NpcVariableStore.Shared(data);

        /// <summary>A new store with every variable at its default.</summary>
        public NpcVariableStore CreateVariables() => new NpcVariableStore(data);

        /// <summary>Builds a WorldSpec from JSON at runtime. Throws NpcImportException on an invalid document.</summary>
        public static WorldSpecAsset FromJson(string json, List<string> warnings = null)
        {
            var parsed = NpcJson.ParseWorldSpec(json, warnings);
            var asset = CreateInstance<WorldSpecAsset>();
            asset.data = parsed;
            asset.name = parsed.projectId;
            return asset;
        }
    }
}
