using System.Collections.Generic;
using NUnit.Framework;
using UnityEngine;

namespace NpcSim.Tests
{
    /// <summary>
    /// Documents exported from tests/v2_fixtures.py by unity/export_test_fixtures.py.
    /// Loaded through the AssetDatabase, so the tests run in the Editor (Edit or Play Mode).
    /// </summary>
    internal static class Fixtures
    {
        public const string Folder = "Packages/com.npcsim.runtime/Tests/Runtime/Fixtures/";

        public static string Text(string fileName)
        {
#if UNITY_EDITOR
            var asset = UnityEditor.AssetDatabase.LoadAssetAtPath<TextAsset>(Folder + fileName);
            Assert.IsNotNull(asset, $"fixture {Folder + fileName} is missing; run unity/export_test_fixtures.py");
            return asset.text;
#else
            Assert.Ignore("fixtures are read through the AssetDatabase and need the Editor");
            return null;
#endif
        }

        public static WorldSpecData World() => Json.NpcJson.ParseWorldSpec(Text("world_spec.json"));

        public static NpcDefinition Npc(string npcId, List<string> warnings = null) =>
            NpcDefinition.FromJson(Text(npcId + ".json"), World(), warnings);
    }
}
