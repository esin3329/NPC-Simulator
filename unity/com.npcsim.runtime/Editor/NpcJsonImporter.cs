using System;
using System.Collections.Generic;
using System.IO;
using System.Text;
using NpcSim.Json;
using UnityEditor.AssetImporters;
using UnityEngine;

namespace NpcSim.Editor
{
    /// <summary>
    /// Imports *.npcworld.json as a <see cref="WorldSpecAsset"/> and *.npc.json as an
    /// <see cref="NpcDefinition"/>. The main object always has the identifier "main", so
    /// overwriting the JSON and reimporting keeps the asset's GUID and file ID and every scene
    /// or prefab reference to it.
    ///
    /// An NPC embeds the nearest WorldSpec: the first *.npcworld.json (by name) in the NPC's
    /// folder, else in the closest parent folder. Changing that file reimports the NPC.
    /// </summary>
    [ScriptedImporter(Version, new[] { NpcExtension, WorldExtension })]
    public sealed class NpcJsonImporter : ScriptedImporter
    {
        public const int Version = 1;
        public const string NpcExtension = "npc.json";
        public const string WorldExtension = "npcworld.json";
        private const string MainIdentifier = "main";

        public override void OnImportAsset(AssetImportContext ctx)
        {
            string path = ctx.assetPath;
            string text;
            try
            {
                text = File.ReadAllText(Path.GetFullPath(path), Encoding.UTF8);
            }
            catch (IOException exc)
            {
                ctx.LogImportError($"{path}: cannot read the file: {exc.Message}");
                return;
            }

            if (path.EndsWith("." + WorldExtension, StringComparison.OrdinalIgnoreCase))
                ImportWorld(ctx, path, text);
            else
                ImportNpc(ctx, path, text);
        }

        private static void ImportWorld(AssetImportContext ctx, string path, string text)
        {
            var warnings = new List<string>();
            WorldSpecData data;
            try
            {
                data = NpcJson.ParseWorldSpec(text, warnings);
            }
            catch (NpcImportException exc)
            {
                ctx.LogImportError($"{path}: {exc.Message}");
                return;
            }
            foreach (var warning in warnings) ctx.LogImportWarning($"{path}: {warning}");

            var asset = ScriptableObject.CreateInstance<WorldSpecAsset>();
            asset.data = data;
            asset.name = BaseName(path, WorldExtension);
            ctx.AddObjectToAsset(MainIdentifier, asset);
            ctx.SetMainObject(asset);
        }

        private static void ImportNpc(AssetImportContext ctx, string path, string text)
        {
            var warnings = new List<string>();
            var definition = ScriptableObject.CreateInstance<NpcDefinition>();
            try
            {
                NpcJson.PopulateDefinition(text, definition, warnings);
            }
            catch (NpcImportException exc)
            {
                UnityEngine.Object.DestroyImmediate(definition);
                ctx.LogImportError($"{path}: {exc.Message}");
                return;
            }
            definition.name = BaseName(path, NpcExtension);

            string worldPath = FindWorldSpec(path);
            if (worldPath == null)
            {
                ctx.LogImportWarning(
                    $"{path}: no *.{WorldExtension} in this folder or a parent folder; variable types and states are unknown. " +
                    "Add the WorldSpec and reimport this NPC.");
            }
            else
            {
                ctx.DependsOnSourceAsset(worldPath);
                try
                {
                    definition.world = NpcJson.ParseWorldSpec(File.ReadAllText(Path.GetFullPath(worldPath), Encoding.UTF8));
                    warnings.AddRange(NpcDocumentChecks.FindReferenceProblems(definition, definition.world));
                }
                catch (Exception exc) when (exc is NpcImportException || exc is IOException)
                {
                    ctx.LogImportWarning($"{path}: WorldSpec {worldPath} could not be read ({exc.Message}); variable types and states are unknown.");
                }
            }
            foreach (var warning in warnings) ctx.LogImportWarning($"{path}: {warning}");

            ctx.AddObjectToAsset(MainIdentifier, definition);
            ctx.SetMainObject(definition);
        }

        /// <summary>The asset path of the WorldSpec an NPC at <paramref name="npcPath"/> uses, or null.</summary>
        public static string FindWorldSpec(string npcPath)
        {
            string directory = ParentOf(npcPath);
            while (!string.IsNullOrEmpty(directory))
            {
                string full = Path.GetFullPath(directory);
                if (Directory.Exists(full))
                {
                    var names = new List<string>();
                    foreach (var file in Directory.GetFiles(full, "*." + WorldExtension))
                        names.Add(Path.GetFileName(file));
                    if (names.Count > 0)
                    {
                        names.Sort(StringComparer.Ordinal);
                        return directory + "/" + names[0];
                    }
                }
                directory = ParentOf(directory);
            }
            return null;
        }

        private static string ParentOf(string assetPath)
        {
            int slash = assetPath.LastIndexOf('/');
            return slash > 0 ? assetPath.Substring(0, slash) : null;
        }

        private static string BaseName(string path, string extension)
        {
            string name = Path.GetFileName(path);
            return name.Substring(0, name.Length - extension.Length - 1);
        }
    }
}
