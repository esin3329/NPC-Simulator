using System.Collections.Generic;
using NpcSim.Json;
using NUnit.Framework;
using UnityEngine;

namespace NpcSim.Tests
{
    public sealed class DocumentTests
    {
        [Test]
        public void UnsupportedSchemaVersion_IsRejected()
        {
            var npc = Assert.Throws<NpcImportException>(() => NpcDefinition.FromJson(Fixtures.Text("unsupported_version.json")));
            StringAssert.Contains("unsupported schema_version \"1.0\"", npc.Message);

            var world = Assert.Throws<NpcImportException>(() => NpcJson.ParseWorldSpec(Fixtures.Text("world_unsupported_version.json")));
            StringAssert.Contains("unsupported schema_version \"1.0\"", world.Message);
        }

        [Test]
        public void MissingOrNonStringSchemaVersion_IsRejected()
        {
            Assert.Throws<NpcImportException>(() => NpcJson.ParseWorldSpec("{\"project_id\": \"p\", \"states\": [\"Idle\"]}"));
            Assert.Throws<NpcImportException>(() => NpcJson.ParseWorldSpec("{\"schema_version\": 2.0, \"project_id\": \"p\", \"states\": [\"Idle\"]}"));
        }

        [Test]
        public void MalformedJsonAndMissingFields_AreImportErrors()
        {
            Assert.Throws<NpcImportException>(() => NpcJson.ParseWorldSpec("{\"schema_version\": \"2.0\", "));
            var missing = Assert.Throws<NpcImportException>(() =>
                NpcJson.ParseWorldSpec("{\"schema_version\": \"2.0\", \"states\": [\"Idle\"]}"));
            StringAssert.Contains("project_id", missing.Message);
        }

        [Test]
        public void WorldSpec_ReadsTypedDefaults()
        {
            var world = Fixtures.World();
            Assert.AreEqual("prj_incinerator", world.projectId);
            CollectionAssert.AreEqual(new[] { "Idle", "Guarded", "Trusting" }, world.states);
            Assert.AreEqual(NpcVariableType.Int, world.FindVariable("player.reputation").type);
            Assert.AreEqual(0, world.FindVariable("player.reputation").DefaultValue());
            Assert.AreEqual(false, world.FindVariable("quest.incinerator_key").DefaultValue());
            Assert.AreEqual("", world.FindVariable("player.title").DefaultValue());
            Assert.IsTrue(world.AllowsAction("give_item"));
            Assert.IsTrue(world.AllowsAction("set_state"));
            Assert.IsFalse(world.AllowsAction("teleport"));
        }

        [Test]
        public void NpcDocument_ReadsTheV2Shape()
        {
            var warnings = new List<string>();
            var npc = Fixtures.Npc("guard_kim", warnings);
            try
            {
                CollectionAssert.IsEmpty(warnings);
                Assert.AreEqual("guard_kim", npc.npcId);
                Assert.AreEqual("경비병 김", npc.profile.displayName);
                Assert.AreEqual("", npc.profile.initialState);
                Assert.AreEqual("root", npc.rootNode);
                Assert.AreEqual(3, npc.nodes.Count);
                var key = npc.FindNode("root").options[1];
                Assert.AreEqual("quest.incinerator_key", key.conditions[0].var);
                Assert.AreEqual("set_state", key.effects[0].action);
                Assert.AreEqual("Trusting", key.effects[0].state);
                Assert.IsFalse(key.effects[0].hasValue);
                Assert.IsTrue(npc.FindNode("bye").isEnd);
            }
            finally
            {
                Object.DestroyImmediate(npc);
            }
        }

        [Test]
        public void UnknownFieldsAndUndeclaredReferences_AreWarnings()
        {
            const string json = @"{
  ""schema_version"": ""2.0"", ""npc_id"": ""x"", ""mood"": ""sad"",
  ""profile"": {""system_name"": ""x"", ""display_name"": ""X"", ""faction"": ""pirates""},
  ""root_node"": ""root"",
  ""nodes"": [{""id"": ""root"", ""speaker"": ""npc"", ""state_context"": ""Idle"", ""text"": ""hi"", ""is_end"": true,
    ""options"": [{""id"": ""o"", ""text"": ""t"", ""next_node_id"": ""root"",
      ""conditions"": [{""var"": ""player.luck"", ""op"": ""=="", ""value"": ""1""}],
      ""effects"": [{""action"": ""teleport""}]}]}]
}";
            var warnings = new List<string>();
            var npc = NpcDefinition.FromJson(json, Fixtures.World(), warnings);
            Object.DestroyImmediate(npc);
            CollectionAssert.Contains(warnings, "mood: unknown field (ignored)");
            CollectionAssert.Contains(warnings, "profile.faction: undeclared faction 'pirates'");
            CollectionAssert.Contains(warnings, "nodes.root.options.o.conditions.0: undeclared variable 'player.luck'");
            CollectionAssert.Contains(warnings, "nodes.root.options.o.effects.0: undeclared action 'teleport'");
        }

        [Test]
        public void DuplicateIdsAndUnknownOperators_AreImportErrors()
        {
            string Doc(string nodes) =>
                "{\"schema_version\": \"2.0\", \"npc_id\": \"x\", \"profile\": {\"system_name\": \"x\", \"display_name\": \"X\", \"faction\": \"f\"}," +
                "\"root_node\": \"a\", \"nodes\": [" + nodes + "]}";
            const string node = "{\"id\": \"a\", \"speaker\": \"s\", \"state_context\": \"Idle\", \"text\": \"t\", \"is_end\": true}";
            Assert.Throws<NpcImportException>(() => NpcDefinition.FromJson(Doc(node + "," + node)));
            const string badOp = "{\"id\": \"a\", \"speaker\": \"s\", \"state_context\": \"Idle\", \"text\": \"t\", \"options\": [" +
                                 "{\"id\": \"o\", \"text\": \"t\", \"next_node_id\": \"a\", \"conditions\": [{\"var\": \"v\", \"op\": \"=>\", \"value\": \"1\"}]}]}";
            Assert.Throws<NpcImportException>(() => NpcDefinition.FromJson(Doc(badOp)));
        }

        [Test]
        public void EffectValue_KeepsTheEmptyString()
        {
            const string json = "{\"schema_version\": \"2.0\", \"npc_id\": \"x\", \"profile\": {\"system_name\": \"x\", \"display_name\": \"X\", \"faction\": \"authority\"}," +
                                "\"root_node\": \"a\", \"nodes\": [{\"id\": \"a\", \"speaker\": \"s\", \"state_context\": \"Idle\", \"text\": \"t\", \"options\": [" +
                                "{\"id\": \"o\", \"text\": \"t\", \"next_node_id\": \"b\", \"effects\": [{\"action\": \"set_variable\", \"key\": \"player.title\", \"value\": \"\"}]}]}," +
                                "{\"id\": \"b\", \"speaker\": \"s\", \"state_context\": \"Idle\", \"text\": \"t\", \"is_end\": true}]}";
            var npc = NpcDefinition.FromJson(json, Fixtures.World());
            var effect = npc.nodes[0].options[0].effects[0];
            Object.DestroyImmediate(npc);
            Assert.IsTrue(effect.hasValue);
            Assert.AreEqual("", effect.Value);
        }
    }

    public sealed class ValueTests
    {
        // Same cases as npcdoc.models.parse_value.
        [TestCase("true", NpcVariableType.Bool, true)]
        [TestCase(" false ", NpcVariableType.Bool, false)]
        [TestCase("-12", NpcVariableType.Int, -12)]
        [TestCase("2147483647", NpcVariableType.Int, 2147483647)]
        [TestCase("1.5", NpcVariableType.Float, 1.5)]
        [TestCase("-3", NpcVariableType.Float, -3.0)]
        [TestCase(" padded ", NpcVariableType.String, " padded ")]
        public void Parse_Accepts(string raw, NpcVariableType type, object expected)
        {
            Assert.IsTrue(NpcValues.TryParse(raw, type, out object value));
            Assert.AreEqual(expected, value);
        }

        [TestCase("True", NpcVariableType.Bool)]
        [TestCase("1", NpcVariableType.Bool)]
        [TestCase("2147483648", NpcVariableType.Int)]
        [TestCase("12345678901", NpcVariableType.Int)]
        [TestCase("1.0", NpcVariableType.Int)]
        [TestCase("+1", NpcVariableType.Int)]
        [TestCase("1e5", NpcVariableType.Float)]
        [TestCase(".5", NpcVariableType.Float)]
        [TestCase("NaN", NpcVariableType.Float)]
        public void Parse_Rejects(string raw, NpcVariableType type)
        {
            Assert.IsFalse(NpcValues.TryParse(raw, type, out _));
        }

        [Test]
        public void Evaluator_ComparesWithTheVariablesType()
        {
            var store = new NpcVariableStore(Fixtures.World());
            store.Declare("player.speed", NpcVariableType.Float, 1.5);
            var evaluator = DefaultConditionEvaluator.Instance;
            bool Check(string var, string op, string value) =>
                evaluator.Evaluate(new Condition { var = var, op = op, value = value }, store);

            Assert.IsTrue(Check("player.reputation", ">=", "0"));
            Assert.IsFalse(Check("player.reputation", ">", "0"));
            Assert.IsTrue(Check("player.reputation", "!=", "1"));
            Assert.IsTrue(Check("player.speed", "<", "2"));
            Assert.IsTrue(Check("quest.incinerator_key", "==", "false"));
            Assert.IsFalse(Check("quest.incinerator_key", ">", "false")); // ordering on bool
            Assert.IsTrue(Check("player.title", "==", ""));
            Assert.IsFalse(Check("player.unknown", "==", "1"));
            Assert.IsFalse(Check("player.reputation", "==", "abc"));
        }

        [Test]
        public void Store_CoercesToTheDeclaredType()
        {
            var store = new NpcVariableStore(Fixtures.World());
            store.Declare("player.speed", NpcVariableType.Float, 1.0);
            store.Set("player.speed", 2);
            Assert.AreEqual(2.0, store.Get("player.speed"));
            Assert.Throws<System.ArgumentException>(() => store.Set("player.reputation", "high"));
            Assert.Throws<System.ArgumentException>(() => store.Set("player.reputation", 1.5f));

            var changes = new List<string>();
            store.Changed += (key, from, to) => changes.Add(key);
            store.Set("player.reputation", 4);
            store.ResetToDefaults();
            Assert.AreEqual(0, store.Get("player.reputation"));
            CollectionAssert.AreEqual(new[] { "player.reputation", "player.reputation", "player.speed" }, changes);
        }
    }
}
