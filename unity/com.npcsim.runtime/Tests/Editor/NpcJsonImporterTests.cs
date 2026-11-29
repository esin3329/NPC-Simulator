using System.IO;
using System.Text;
using System.Text.RegularExpressions;
using NUnit.Framework;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.TestTools;

namespace NpcSim.Editor.Tests
{
    /// <summary>Imports the fixtures as real *.npc.json / *.npcworld.json assets in a temporary folder.</summary>
    public sealed class NpcJsonImporterTests
    {
        private const string Fixtures = "Packages/com.npcsim.runtime/Tests/Runtime/Fixtures/";
        private const string Root = "Assets/__NpcSimImporterTests";
        private const string NpcFolder = Root + "/Npcs";
        private const string WorldPath = Root + "/WorldSpec.npcworld.json";
        private const string NpcPath = NpcFolder + "/guard_kim.npc.json";
        private const string ScenePath = Root + "/Reference.unity";

        [SetUp]
        public void SetUp()
        {
            AssetDatabase.DeleteAsset(Root);
            Directory.CreateDirectory(NpcFolder);
            AssetDatabase.Refresh();
        }

        [TearDown]
        public void TearDown()
        {
            AssetDatabase.DeleteAsset(Root);
        }

        private static string Fixture(string name) =>
            AssetDatabase.LoadAssetAtPath<TextAsset>(Fixtures + name).text;

        private static void Write(string assetPath, string text)
        {
            File.WriteAllText(Path.GetFullPath(assetPath), text, new UTF8Encoding(false));
            AssetDatabase.ImportAsset(assetPath, ImportAssetOptions.ForceSynchronousImport | ImportAssetOptions.ForceUpdate);
        }

        [Test]
        public void ImportsWorldSpecAndNpcWithTheParentFoldersWorldSpec()
        {
            Write(WorldPath, Fixture("world_spec.json"));
            Write(NpcPath, Fixture("guard_kim.json"));

            var world = AssetDatabase.LoadAssetAtPath<WorldSpecAsset>(WorldPath);
            var npc = AssetDatabase.LoadAssetAtPath<NpcDefinition>(NpcPath);
            Assert.IsNotNull(world);
            Assert.IsNotNull(npc);
            Assert.AreEqual("prj_incinerator", world.ProjectId);
            Assert.AreEqual("guard_kim", npc.npcId);
            Assert.IsTrue(npc.HasWorld);
            Assert.AreEqual("prj_incinerator", npc.world.projectId);
            Assert.AreEqual(WorldPath, NpcJsonImporter.FindWorldSpec(NpcPath));
        }

        [Test]
        public void ChangingTheWorldSpecReimportsTheNpc()
        {
            Write(WorldPath, Fixture("world_spec.json"));
            Write(NpcPath, Fixture("guard_kim.json"));

            Write(WorldPath, Fixture("world_spec.json").Replace("\"Trusting\"", "\"Trusting\", \"Hostile\""));
            AssetDatabase.Refresh();

            var npc = AssetDatabase.LoadAssetAtPath<NpcDefinition>(NpcPath);
            CollectionAssert.Contains(npc.world.states, "Hostile");
        }

        [Test]
        public void OverwritingTheJson_KeepsSceneReferences()
        {
            Write(WorldPath, Fixture("world_spec.json"));
            Write(NpcPath, Fixture("guard_kim.json"));
            string guid = AssetDatabase.AssetPathToGUID(NpcPath);

            // Single mode: the test runner's own untitled scene cannot stay open next to a new one.
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var gameObject = new GameObject("Guard");
            gameObject.AddComponent<NpcController>().definition = AssetDatabase.LoadAssetAtPath<NpcDefinition>(NpcPath);
            Assert.IsTrue(EditorSceneManager.SaveScene(scene, ScenePath));
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single); // unload it

            // Re-export: same path, new content.
            Write(NpcPath, Fixture("guard_kim.json").Replace("root 대사", "다시 내보낸 대사"));
            Assert.AreEqual(guid, AssetDatabase.AssetPathToGUID(NpcPath));

            var reopened = EditorSceneManager.OpenScene(ScenePath, OpenSceneMode.Single);
            var controller = reopened.GetRootGameObjects()[0].GetComponent<NpcController>();
            Assert.IsNotNull(controller.definition, "the scene lost its reference to the NPC");
            Assert.AreEqual(NpcPath, AssetDatabase.GetAssetPath(controller.definition));
            Assert.AreEqual("다시 내보낸 대사", controller.definition.FindNode("root").text);
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
        }

        [Test]
        public void UnsupportedSchemaVersion_IsAnImportError()
        {
            Write(WorldPath, Fixture("world_spec.json"));
            LogAssert.Expect(LogType.Error, new Regex("unsupported schema_version \"1.0\""));
            Write(NpcPath, Fixture("unsupported_version.json"));

            Assert.IsNull(AssetDatabase.LoadAssetAtPath<NpcDefinition>(NpcPath));
        }

        [Test]
        public void NpcWithoutAWorldSpec_ImportsWithAWarning()
        {
            LogAssert.Expect(LogType.Warning, new Regex("no \\*\\.npcworld\\.json"));
            Write(NpcPath, Fixture("guard_kim.json"));

            var npc = AssetDatabase.LoadAssetAtPath<NpcDefinition>(NpcPath);
            Assert.IsNotNull(npc);
            Assert.IsFalse(npc.HasWorld);
        }
    }
}
